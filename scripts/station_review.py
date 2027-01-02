#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare a guided edit with the running station. Only the interactive stage 8 may remove rows."""
import csv
import io
import json
import os
import subprocess
import sys
import textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import station_values as sv  # noqa: E402

# The hash of the files that the last reviewed apply installed. The operator may change them in the review.
RECEIPT = "reviewed-values.sha256"
CALL_CONFLICT = "The station has a different call. Reopen setup and keep the active call."
# What the person must do after another sound card: its levels are not those of the earlier card.
CARD_STEPS = ("DO NOT TRANSMIT ON THE AIR before these steps are done, in this order:",
              "  1. Connect the radio to a dummy load. Restart the computer.",
              "  2. Set the receive level and the transmit drive on the RADIO screen.",
              "  3. On the STEPS screen, confirm DUMMY LOAD again.",
              '  4. In Station Setup, select "Test the transmitter into the dummy load". It must pass.')


def contacts(files):
    rows = sv.rows(files["book.csv"], "book.csv", sv.BOOK_COLUMNS, ("name", "service")) if "book.csv" in files else []
    result = {}
    for row in rows:
        name = " ".join(row["name"].upper().split())
        if name in result:
            raise sv.Refused("two contacts have the same name. Give each contact a different name.")
        result[name] = row
    return result


def live_book(api):
    entries = api({"cmd": "book_list"})["entries"]
    book = {e["name"]: e for e in entries}
    if len(book) != len(entries):
        raise sv.Refused("a contact name occurs twice on the station. Check the address book first.")
    return book


def addresses(text):
    return list(dict.fromkeys(" ".join(sv.lines(text)).replace(",", " ").upper().split()))


def title(files, name):
    """The name of a service for a person, from its table."""
    for text in (files.get(f"services/{name}.json"), sv.read_text(os.path.join(sv.ETC, "services", f"{name}.json")),
                 sv.read_text(os.path.join(sv.REPO, "plans", "services", f"{name}.json"))):
        try:
            return json.loads(text)["display_name"]
        except (ValueError, KeyError, TypeError):
            pass
    return name


def field(entry, key):
    val = entry.get(key) or ""
    return ";".join(val) if isinstance(val, list) else str(val)


def contact_text(files, row):
    more = [f"{k} {field(row, k)}" for k in ("ri", "ale", "members", "note") if field(row, k).strip()]
    return "  ".join([field(row, "call") or field(row, "kind") or "(no address)", title(files, row["service"]), *more])


def keep_contact(files, name, entry):
    """book.csv with the station's values in the row of this contact. Each other row stays."""
    reader = csv.DictReader(io.StringIO(files["book.csv"]))
    rows, head = list(reader), list(reader.fieldnames)
    head += [k for k in sv.BOOK_COLUMNS if k not in head and field(entry, k)]
    rows = [{k: field(entry, k) for k in head} if " ".join(row["name"].upper().split()) == name else row for row in rows]
    out = io.StringIO()
    writer = csv.DictWriter(out, head, restval="", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return {"book.csv": out.getvalue()}


def system():
    """The devices of this computer, read by name. A test replaces it."""
    import radio_install
    return radio_install.System()


def radio_host(state_dir):
    """Where a change of the installed radio goes. A test replaces it."""
    import guided_setup
    import station_radio
    return station_radio.Host(state_dir, os.path.dirname(os.path.dirname(guided_setup.radio_tool())))


def card_change(files, state_dir):
    """(old, new) when the setup names another sound card than the installed radio has, or an earlier change is not
    complete, and nothing else of the radio differs; else None. Only a radio that this installation installed is
    changed."""
    if not os.path.exists(os.path.join(state_dir, "radio-side.done")):
        return None
    have, mine = sv.installed_table(), files.get("radios.json", "{}")
    if sv.head_row(have) or sv.head_row(mine):
        return None
    old = sv.key_values(sv.read_text(os.path.join(sv.ETC, "gale-key.conf")) or "", "gale-key.conf").get("audio-card")
    new = sv.key_values(files.get("gale-key.conf", ""), "gale-key.conf").get("audio-card")
    earlier = sv.open_card_change(state_dir)
    if not old or not new or old == new and earlier is None:
        return None
    if old == new:
        old = next((c for c in earlier if c != new), new)
    try:
        table = json.loads(have)
        for row in table.get("patchConnectionsTable") or []:
            if str(row.get("patchPortB")).startswith("audio:"):  # sound_card() refuses a card that a person set
                row["patchPortB"] = f"audio:{new}"
        return (old, new) if table == json.loads(mine) else None
    except (ValueError, AttributeError):
        return None


def keep_line(files, line):
    """core-settings.conf, and gale-key.conf where it names a line, with the PTT line of the station."""
    from guided_setup import set_line
    out = {"core-settings.conf": set_line(files["core-settings.conf"], "ptt-line", line)}
    if sv.key_values(files.get("gale-key.conf", ""), "gale-key.conf").get("ptt-line"):
        out["gale-key.conf"] = set_line(files["gale-key.conf"], "ptt-line", line.lower())
    return out


def radio_rows(text):
    try:
        return json.loads(text or "{}").get("radios") or []
    except (ValueError, AttributeError):
        return []


def channel_list(text):
    try:
        return {str(c.get("label")): c for c in json.loads(text or "{}").get("channels") or []}
    except (ValueError, AttributeError):
        return {}


def installed(rel):
    return os.path.join(sv.GALE_DIR, rel.split("/", 1)[1])


def owned(state, kind, key, value):
    previous = state.old.get(state.h([kind, key]))
    return previous and previous[1] == state.h(value)


def unchanged(row, entry):
    for key, val in row.items():
        if val.strip():
            actual = entry.get(key, "")
            if isinstance(actual, list):
                actual = " ".join(actual)
                val = val.replace("|", " ").replace(";", " ")
            if " ".join(val.split()).upper() != " ".join(actual.split()).upper():
                return False
    return True


class Review:
    """The live values read for this confirmation only. Never put them in the installation log.

    asks: the values that were changed on the station. The person chooses one for each: {key: (question, lines of the
    station, lines of the setup, keep)}. keep() gives the changes of the files that take the station's value.
    use_setup: the keys for which the person chose the value of the setup."""

    def __init__(self, files, state_dir, api, use_setup=frozenset()):
        self.files, self.state, self.api = files, sv.State(state_dir), api
        self.use_setup, self.asks = frozenset(use_setup), {}
        self.lines, self.conflicts, self.differences = [], [], []
        self.remove, self.swap, self.clear, self.replace = {}, {}, {}, {}
        self.card = None  # (old, new) sound card of the installed radio, that apply() sets
        self.station_line = self.new_line = None  # the PTT line of the station, and the one that apply() sets
        self.snapshot = {}
        self.status = api({"cmd": "setup_status"})
        call = sv.station_of(files)
        self.new = self.status["setup_needed"]
        self.silent = None
        if self.new:
            self.differences.append("station call")
        else:
            if call and self.status.get("call") != call:
                self.conflicts.append(CALL_CONFLICT)
            status = api({"cmd": "status"})
            self.silent = status.get("emcon") is True
            if status.get("training"):
                raise sv.Refused("leave training before checking the active station.")
        for rel in sorted(files):
            show = COVER.get(sv.kind_of(rel), Review.other_line)
            if show:
                show(self, rel)
        if self.card is None and sv.open_card_change(state_dir) is not None:
            self.lines += sv.CARD_OPEN
        self.book()
        self.identities()
        if any(r.get("transmit") for r in radio_rows(files.get("radios.json"))):
            self.lines.append("This step starts no program that transmits and gives no permission to transmit.")

    def title(self, name):
        return title(self.files, name)

    def once(self, line):
        if line not in self.lines:
            self.lines.append(line)

    def ask(self, key, question, station, setup, keep):
        self.asks[key] = (question, station, setup, keep)

    def will(self, kind, key, current, wanted, default=None):
        """What State.apply does with these values: "same", "set" or "kept" (the station's value stays)."""
        old = self.state.old.get(self.state.h([kind, key])) or [None, None]
        mine = current is not None and old[1] == self.state.h(current)
        if current == wanted or mine and old[0] == self.state.h(wanted):
            return "same"
        return "set" if current is None or current == default or mine else "kept"

    def call_line(self, rel):
        call = sv.station_of(self.files)
        if call:
            self.lines.append(f"Set the station call  {call}" if self.new else
                              f"Keep the station call  {self.status.get('call')}")

    def service_line(self, rel):
        name = os.path.basename(rel)
        wanted = sv.named_table(self.files[rel].encode(), name).decode()
        current = sv.read_text(os.path.join(sv.ETC, rel))
        default = sv.read_text(os.path.join(sv.REPO, "plans", rel))
        if current is not None and sv.before_naming(current.encode(), name) is not None:
            default = current
        what = self.will("service tables", rel, current, wanted, default)
        new = json.loads(wanted)["messages"]
        try:
            old = json.loads(current or default)["messages"]
        except (ValueError, KeyError, TypeError):
            old = None
        t, on = self.title(name[:-5]), lambda m: "ON" if m.get("encryption") else "OFF"
        if what == "same":
            self.lines.append(f"Keep {t}: encryption {on(new)}")
        elif what == "kept":
            self.lines.append(f"Keep the {t} settings that were changed on the station: encryption "
                              f"{on(old or {})}. Yours (encryption {on(new)}) are not used.")
        elif old is None or on(old) == on(new):
            self.lines.append(f"Set the {t} settings: encryption {on(new)}")
        else:
            self.lines.append(f"Change {t}: encryption {on(old)} to {on(new)}")
        if what == "set" and old and old.get("module") != new.get("module"):
            self.lines.append(f"Change the message rules of {t}")

    def channel_line(self, rel):
        current = sv.read_text(os.path.join(sv.ETC, rel))
        default = sv.read_text(os.path.join(sv.REPO, "plans", rel))
        what = self.will("channel tables", rel, current, self.files[rel], default)
        t = self.title(os.path.basename(rel)[:-5])
        before, after = channel_list(current), channel_list(self.files[rel])
        if what == "same":
            self.lines.append(f"Keep the {t} channel list")
        elif what == "kept":
            self.lines.append(f"Keep the {t} channel list that was changed on the station. Yours is not used.")
        elif not before:
            self.lines.append(f"Set the {t} channel list: {', '.join(after) or '(no channel)'}")
        else:
            parts = [f"{verb} {', '.join(names)}" for verb, names in (
                ("add", [n for n in after if n not in before]), ("remove", [n for n in before if n not in after]),
                ("change", [n for n in after if n in before and after[n] != before[n]])) if names]
            self.lines.append(f"Change the {t} channel list: {'; '.join(parts) or 'its other settings'}")

    def plan_lines(self, rel):
        live = [] if self.new else self.api({"cmd": "channels_list"})["channels"]
        for row in sv.rows(self.files[rel], rel, sv.CHANNEL_COLUMNS, ("name", "service")):
            want = {"name": row["name"].upper(), "service": row["service"]}
            if row.get("label"):
                want["label"] = row["label"].upper()
            entry = next((c for c in live if str(c.get("name", "")).upper() == want["name"]
                          and c.get("held") is not False), None)
            current = entry and {k: str(entry.get(k) or "") if k == "service" else str(entry.get(k) or "").upper()
                                 for k in want}
            what = self.will("channel plan", want["name"], current, want)
            if what == "set":
                self.lines.append(f"{'Change' if current else 'Add'} channel {want['name']} "
                                  f"({self.title(row['service'])}) in the channel plan")
            elif what == "kept":
                self.lines.append(f"Keep channel {want['name']} as it was changed on the station")

    def settings_line(self, rel):
        want = sv.key_values(self.files[rel], rel).get("ptt-line")
        if not want:
            return
        current = None
        if not self.new:
            keying = self.api({"cmd": "keying_settings"}).get("keying") or {}
            current = str(keying.get("ptt_line") or "").upper() or None
        self.station_line = self.snapshot["ptt-line"] = current
        what = self.will("core settings", "ptt-line", current, want)
        if current and current != want:
            self.differences.append("PTT line")
        if what == "kept":
            if ("ptt-line",) not in self.use_setup:
                self.ask(("ptt-line",), "The PTT line on the station is different from your setup.", [current], [want],
                         lambda files, current=current: keep_line(files, current))
                return
            what, self.new_line = "set", want
        self.lines.append(f"Set the PTT line of the message service  {want}" if what == "set" else
                          f"Keep the PTT line of the message service  {current}")

    def radio_line(self, rel):
        table = self.files.get("radios.json", "{}")
        have = sv.installed_table()
        if sv.head_row(table) or sv.head_row(have):
            self.once("The radio is on a Raspberry Pi. This setup does not change it.")
            return
        mine = next((r for r in radio_rows(table) if r.get("transmit")), None)
        old = next((r for r in radio_rows(have) if r.get("transmit")), None)
        if rel == "radios.json":
            for row in radio_rows(table):
                if row.get("sdrInput"):
                    self.lines.append(f"Receiver input  {row['sdrInput']}")
            if mine is None:
                self.lines.append("Keep the installed radio. Your setup names no transmitter, but a radio is not "
                                  "removed." if old else "No transmitter")
                return
            ports = (f"{mine.get('radio')}: control port {os.path.basename(str(mine.get('cat_port')))}, PTT port "
                     f"{os.path.basename(str(mine.get('ptt_port')))}")
            if old is None:
                self.lines.append(f"Install the radio  {ports}")
            elif radio_rows(have) == radio_rows(table):
                self.lines.append(f"Keep the installed radio  {ports}")
            else:
                self.lines.append("Keep the installed radio. The radio in your setup is not installed by this version.")
        elif rel == "gale-key.conf":
            new = sv.key_values(self.files[rel], rel)
            now = sv.key_values(sv.read_text(os.path.join(sv.ETC, rel)) or "", rel)
            card = f"sound card {new.get('audio-card', '(none)')}"
            facts = f"PTT line {new.get('ptt-line', '(none)').upper()}, {card}"
            what = "PTT line and sound card"
            # The line of an installed radio is the setting of the station: settings_line (core-settings.conf, which
            # sorts before this file) shows it. The installed file keeps the first line only.
            if old is not None and self.station_line:
                new = {k: v for k, v in new.items() if k != "ptt-line"}
                facts, what = card, "sound card"
            change = card_change(self.files, os.path.dirname(self.state.path))
            if change:
                self.card = self.snapshot["card"] = change
                if change[1] not in system().audio_cards():
                    self.conflicts.append(f"The sound card {change[1]} is not connected, or it is not a USB card "
                                          "with an input and an output. Connect it, then apply again.")
                else:
                    try:
                        set_card(os.path.dirname(self.state.path), change[1], write=False)
                    except sv.Refused as e:
                        self.conflicts.append(f"{e}.")
                self.lines.append(f"Change the sound card of the radio: {change[0]} to {change[1]}")
                if sv.open_card_change(os.path.dirname(self.state.path)) is not None:
                    self.lines.append("An earlier change of the sound card is not complete. This completes it.")
                self.lines += CARD_STEPS
            elif old is None:
                self.lines.append(f"Set for the radio: {facts}")
            elif all(now.get(k, "").lower() == v.lower() for k, v in new.items()):
                self.lines.append(f"Keep for the radio: {facts}")
            else:
                self.lines.append(f"Keep the installed {what}. Your setup has other values, and this version does "
                                  "not install them.")
        else:
            part = rel.split("/")[0]
            self.once({"radios": "Radio data from your files, for the radio installation",
                       "ram": "Memory folder for the transmit audio, for the radio installation",
                       "health": "Limits of the health notices",
                       "chrony": "Time settings of the radio computer"}.get(part, f"Radio settings from your files: {part}"))

    def tuner_line(self, rel):
        self.lines.append("Set the tuner from your files")

    def time_line(self, rel):
        self.lines.append("Set the time servers from your files")

    def unused_line(self, rel):
        self.once(f"Not installed by this version, from your files: {rel.split('/')[0]}")

    def other_line(self, rel):
        self.lines.append(f"Change from your files: {rel.split('/')[0]}")

    def book(self):
        if "book.csv" not in self.files:
            return  # An omitted book is not a request to clear it.
        target = contacts(self.files)
        entries = {} if self.new else live_book(self.api)
        self.snapshot["book"] = entries
        for name, row in target.items():
            entry = entries.get(name)
            if entry and entry.get("call"):
                self.lines.append(f"Active contact {name}  {entry['call']} ({self.title(entry['service'])})")
            if entry and unchanged(row, entry):
                self.lines.append(f"Keep contact {name}")
                continue
            self.differences.append("address book")
            what = f"{name}  {contact_text(self.files, row)}"
            bad = sv.no_message_call(row, (entry or {}).get("call"))
            if bad and (not entry or self.ours(row, entry) or ("contact", name) in self.use_setup):
                # Said here, before the old contact is removed: the core would not take the new row.
                self.conflicts.append(f"The contact {name} cannot go in the station's address book: messages cannot "
                                      f"go to {bad}. Use {sv.MESSAGE_CALL}, or give its ALE address.")
                continue
            if not entry:
                self.lines.append(f"Add contact {what}")
            elif self.ours(row, entry):
                self.lines.append(f"Change contact {what}")
            elif ("contact", name) in self.use_setup:
                self.swap[name] = entry
                self.lines.append(f"Replace the station's contact {name}  {contact_text(self.files, entry)}")
                self.lines.append(f"  with {contact_text(self.files, row)}")
            else:
                self.ask(("contact", name), f"The contact {name} on the station is different from your setup.",
                         [contact_text(self.files, entry)], [contact_text(self.files, row)],
                         lambda files, name=name, entry=entry: keep_contact(files, name, entry))
        for name, entry in entries.items():
            if name in target:
                continue
            if entry.get("call"):
                self.lines.append(f"Active contact {name}  {entry['call']} ({self.title(entry['service'])})")
            if self.managed(entry):
                self.remove[name] = entry
                self.lines.append(f"Remove contact {name} ({self.title(entry['service'])})")
                self.differences.append("removed contact still present")
            else:
                self.lines.append(f"Keep station contact {name}")

    def ours(self, row, entry):
        """True when the apply itself replaces this contact: it is as the installation set it."""
        want = {k: v.strip().upper() for k, v in row.items() if v.strip()}
        want["service"] = row["service"]
        current = {k: (" ".join(v) if isinstance(v, list) else str(v or "")).upper()
                   for k, v in ((k, entry.get(k)) for k in want)}
        current["service"] = row["service"]
        return (entry["service"] == row["service"] and self.managed(entry)
                and self.will("address book", [row["service"], want["name"]], current, want) != "kept")

    def managed(self, entry):
        key = [entry["service"], entry["name"]]
        return entry.get("source") == "install" and self.state.h(["address book", key]) in self.state.old

    def identities(self):
        services = {r.split("/")[1] for r in self.files if r.startswith(("identity/", "peer/"))}
        services.update(r[9:-5] for r in self.files if sv.kind_of(r) == "service")
        # An edit of one service must not clear a peer list for a different service.
        # A minimal folder can lose its last service reference with its last contact.
        for name in sorted({entry["service"] for entry in self.remove.values()} - services):
            self.compare_file(f"peer/{name}/{sv.S5066_PEERS}", "5066 peer list", name)
        for name in sorted(services):
            self.address(name)
            self.compare_file(f"identity/{name}/own_5066_address.txt", "5066 node address", name)
            self.compare_file(f"peer/{name}/{sv.S5066_PEERS}", "5066 peer list", name)

    def address(self, name):
        rel = f"identity/{name}/own_address.txt"
        if rel not in self.files and self.state.h(["own address", name]) not in self.state.old:
            return
        t = self.title(name)
        current = []
        if not self.new:
            try:
                current = self.api({"cmd": "identity_get", "service": name})["addresses"]
            except sv.Refused:
                # The station refuses a service that it does not have. One that the apply adds has no address yet.
                if sv.read_text(os.path.join(sv.ETC, "services", f"{name}.json")) is not None:
                    raise
        self.snapshot[rel] = current
        want = addresses(self.files.get(rel, ""))
        self.lines.append(f"Active address for {t}  {' '.join(current) or '(none)'}")
        if want == current:
            return
        self.differences.append(f"{t} address")
        changed = current and not owned(self.state, "own address", name, current)
        if changed and ("address", name) not in self.use_setup:
            self.ask(("address", name), f"Your address in {t} on the station is different from your setup.",
                     [" ".join(current)], [" ".join(want) or "(none)"],
                     lambda files, rel=rel, current=current: {rel: "".join(f"{a}\n" for a in current)})
            return
        if changed or not want:
            self.clear[name] = current  # the next step then sets the addresses of the setup
        self.lines.append(f"Set address for {t}  {' '.join(want)}" if want else f"Remove the address for {t}")

    def compare_file(self, rel, kind, name):
        text = sv.read_text(installed(rel))
        wanted = self.files.get(rel)
        mine = owned(self.state, kind, rel, text)
        t, key = self.title(name), ("file", rel)
        what = "node address" if kind == "5066 node address" else "node addresses of the other stations"
        if wanted is None and not text:
            return

        def ask():
            self.ask(key, f"The {what} in {t} on the station {'is' if what == 'node address' else 'are'} different "
                     "from your setup.", sv.lines(text), sv.lines(wanted or "") or ["(none)"],
                     lambda files, rel=rel, text=text: {rel: text})

        if wanted is None and not mine:
            if self.state.h([kind, rel]) not in self.state.old:
                self.lines.append(f"Keep the independent {t} {kind}")
                return
            if key not in self.use_setup:
                self.differences.append(f"{t} {kind}")
                ask()
                return
        self.snapshot[rel] = text
        if kind == "5066 peer list":
            before = dict(sv.peer_lines((text or "").encode()))
            after = dict(sv.peer_lines((wanted or "").encode()))
            for call in sorted(before.keys() | after.keys()):
                verb = ("Keep" if before.get(call) == after.get(call) else "Remove" if call not in after
                        else "Add" if call not in before else "Change")
                self.lines.append(f"{verb} {t} peer {call}")
                if call in before:
                    self.lines.append(f"  Active node  {before[call]}")
                if call in after and before.get(call) != after[call]:
                    self.lines.append(f"  Proposed node  {after[call]}")
        else:
            self.lines.append(f"Active {t} node address  {(text or '').strip() or '(none)'}")
            if wanted is not None and wanted != text:
                self.lines.append(f"Set {t} node address  {' '.join(sv.lines(wanted))}")
        if wanted == text:
            return
        self.differences.append(f"{t} {kind}")
        if text is not None and not mine and key not in self.use_setup:
            ask()
        elif wanted is None or text is not None and not mine:
            self.replace[rel] = text
            self.lines.append(f"{'Remove' if wanted is None else 'Replace'} the installed {t} {kind}")

    def password(self):
        """The change of the sound card needs the password. Call it before the first change of this apply."""
        if self.card:
            ask_password(radio_host(os.path.dirname(self.state.path)))

    def apply(self, confirm):
        if self.conflicts or self.asks:
            raise sv.Refused(" ".join(self.conflicts + [q for q, *_ in self.asks.values()]))
        if self.silent is False:
            raise sv.Refused("radio silence (EMCON) is off. Press F11 on the station screen to turn it on. Then apply "
                             "your changes again.")
        if not confirm():
            raise sv.Refused("cancelled. Station values were not applied. Reopen setup to continue.")
        self.password()
        state_dir = os.path.dirname(self.state.path)
        fresh = Review(self.files, state_dir, self.api, self.use_setup)
        if (self.snapshot != fresh.snapshot or self.status != fresh.status or self.state.old != fresh.state.old
                or fresh.conflicts or fresh.asks or fresh.silent is False):
            raise sv.Refused("station values changed during review. Reopen setup and review them again.")
        for name, expected in {**self.remove, **self.swap}.items():
            if live_book(self.api).get(name) != expected:
                raise sv.Refused("the contact changed. Reopen setup and review the address book.")
            self.api({"cmd": "book_remove", "name": name})
            if name in live_book(self.api):
                raise sv.Refused("a removed contact remains in the book. Check it on the station.")
        for name, old in self.clear.items():
            if self.api({"cmd": "identity_get", "service": name})["addresses"] != old:
                raise sv.Refused("the station address changed. Review it again.")
            self.api({"cmd": "identity_set", "service": name, "addresses": ""})
        if self.card:
            set_card(state_dir, self.card[1])
        if self.new_line:
            self.api({"cmd": "settings_set", "key": "ptt-line", "value": self.new_line})
        for rel, old in self.replace.items():
            path = installed(rel)
            if os.path.islink(path) or sv.read_text(path) != old:
                raise sv.Refused("a node address or peer list changed. Reopen setup and review it again.")
            sv.write_private(os.path.join(state_dir, "restart-needed"), "Node values changed.\n")
            os.unlink(path)
        result = sv.tables(self.files, state_dir)
        return 10 if self.replace else result


def ask_password(host):
    """sudo asks at the terminal now, when it needs a password. The later commands cannot ask."""
    def ready():
        return not subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode
    if not host.root and not ready() and (subprocess.run(["sudo", "-v"]).returncode or not ready()):
        raise sv.Refused("the change of the sound card needs your password. Nothing was changed. Apply again.")


def set_card(state_dir, new, write=True):
    """Write the installed files for the sound card new; write=False only examines them."""
    host = radio_host(state_dir)
    import station_radio
    try:
        station_radio.sound_card(host, new, write)
    except (host.ri.Failed, OSError, subprocess.SubprocessError, KeyboardInterrupt):
        if sv.open_card_change(state_dir) is None:
            raise
        raise sv.Refused(" ".join(sv.CARD_OPEN)) from None


# How the review shows each kind of station file (sv.PLACES). None: book() and identities() show it.
# A test fails for a kind that is not here.
COVER = {"conf": Review.call_line, "book": None, "plan": Review.plan_lines, "settings": Review.settings_line,
         "service": Review.service_line, "channel": Review.channel_line, "identity": None, "address5066": None,
         "peers": None, "time": Review.time_line, "radio": Review.radio_line, "tuner": Review.tuner_line,
         "unused": Review.unused_line, "manual": Review.unused_line}


def say(*lines):
    for line in lines:
        indent = line[:len(line) - len(line.lstrip(" "))]
        print(textwrap.fill(line.lstrip(" "), 80, initial_indent=indent, subsequent_indent=indent + "  ",
                            break_long_words=False, break_on_hyphens=False) if line else "")


def choose(plan):
    """Ask for each value that was changed on the station: (changes of the files, keys of the setup's values)."""
    changes, use_setup, files = {}, set(), plan.files
    for key, (question, station, setup, keep) in plan.asks.items():
        say("", question, "  On the station:", *(f"    {x}" for x in station), "  In your setup:",
            *(f"    {x}" for x in setup), "  1  Keep the one of the station. Your setup takes it.",
            "  2  Use the one of your setup. It replaces the one of the station.",
            "Nothing changes before you type Y at the end.")
        while True:
            answer = input("Type 1 or 2.\n> ").strip()
            if answer in ("1", "2"):
                break
            if answer == "stop":
                raise KeyboardInterrupt
            say("Type 1 or 2, or stop.")
        if answer == "2":
            use_setup.add(key)
        else:
            changed = keep(files)
            changes.update(changed)
            files = {**files, **changed}
    return changes, use_setup


def main(top, state_dir):
    try:
        files = sv.built(top)[0]
        plan = Review(files, state_dir, sv.api)
        changes, use_setup = choose(plan)
        wanted = {**files, **changes}
        if changes or use_setup:
            try:
                sv.check(wanted)
            except sv.Refused as e:
                raise sv.Refused(f"your setup cannot take the value of the station: {e}. Apply again and choose 2, or "
                                 "correct that value on the station screen.") from None
            plan = Review(wanted, state_dir, sv.api, use_setup)
        say("REVIEW STATION CHANGES", *plan.lines)

        def yes():
            answer = input("Apply the listed changes, including any removals? Type Y to apply. ")
            if sv.built(top)[0] != files:
                raise sv.Refused("your files changed. Reopen setup and review them again.")
            if answer.strip().upper() != "Y":
                return False
            if changes:
                plan.password()  # the save below is the first change of this run
                import guided_setup  # its save checks the new folder, then exchanges the two folders in one step
                guided_setup.Folder(top).save(changes)
            return True
        result = plan.apply(yes)
        sv.write_private(os.path.join(state_dir, RECEIPT), sv.State.h(wanted))
        return result
    except sv.Refused as e:
        from guided_setup import plain, wrap
        print(wrap(plain(e)), file=sys.stderr)
    except (KeyboardInterrupt, EOFError):
        print("Cancelled. Reopen setup to check your values.", file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError):
        print("Cannot complete the review. Check the station services and retry from setup.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
