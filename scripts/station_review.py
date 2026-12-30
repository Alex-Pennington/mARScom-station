#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare a guided edit with the running station. Only the interactive stage 8 may remove rows."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import station_values as sv  # noqa: E402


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
    """The live values read for this confirmation only. Never put them in the installation log."""

    def __init__(self, files, state_dir, api):
        self.files, self.state, self.api = files, sv.State(state_dir), api
        self.lines, self.conflicts, self.differences = [], [], []
        self.remove, self.clear, self.replace = {}, {}, {}
        self.snapshot = {}
        self.status = api({"cmd": "setup_status"})
        call = sv.station_of(files)
        self.new = self.status["setup_needed"]
        self.silent = None
        if self.new:
            self.differences.append("station call")
        else:
            if call and self.status.get("call") != call:
                self.conflicts.append("The station has a different call. Reopen setup and keep the active call.")
            status = api({"cmd": "status"})
            self.silent = status.get("emcon") is True
            if status.get("training"):
                raise sv.Refused("leave training before checking the active station.")
        self.book()
        self.identities()

    def book(self):
        if "book.csv" not in self.files:
            return  # An omitted book is not a request to clear it.
        target = contacts(self.files)
        entries = {} if self.new else live_book(self.api)
        self.snapshot["book"] = entries
        for name, row in target.items():
            entry = entries.get(name)
            if entry and entry.get("call"):
                self.lines.append(f"Active contact {name}  {entry['call']} ({entry['service']})")
            if entry and unchanged(row, entry):
                self.lines.append(f"Keep contact {name}")
                continue
            self.differences.append("address book")
            if entry and (not self.managed(entry) or entry["service"] != row["service"]):
                self.conflicts.append(f"Keep contact {name} from the station. Choose another name in setup.")
            else:
                address = row.get("call") or row.get("kind") or ""
                self.lines.append(("Change" if entry else "Add") + f" contact {name}  {address} ({row['service']})")
        for name, entry in entries.items():
            if name in target:
                continue
            if entry.get("call"):
                self.lines.append(f"Active contact {name}  {entry['call']} ({entry['service']})")
            if self.managed(entry):
                self.remove[name] = entry
                self.lines.append(f"Remove contact {name} ({entry['service']})")
                self.differences.append("removed contact still present")
            else:
                self.lines.append(f"Keep station contact {name}")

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
            rel = f"identity/{name}/own_address.txt"
            if not self.new and (rel in self.files or self.state.h(["own address", name]) in self.state.old):
                current = self.api({"cmd": "identity_get", "service": name})["addresses"]
                self.snapshot[rel] = current
                want = addresses(self.files.get(rel, ""))
                self.lines.append(f"Active address for {name}  {' '.join(current) or '(none)'}")
                if want != current:
                    self.differences.append(f"{name} address")
                    if current and not owned(self.state, "own address", name, current):
                        self.conflicts.append(f"Keep the changed {name} address. Match it in setup first.")
                    elif not want:
                        self.clear[name] = current
                        self.lines.append(f"Remove the address for {name}")
                    else:
                        self.lines.append(f"Set address for {name}  {' '.join(want)}")
            self.compare_file(f"identity/{name}/own_5066_address.txt", "5066 node address", name)
            self.compare_file(f"peer/{name}/{sv.S5066_PEERS}", "5066 peer list", name)

    def compare_file(self, rel, kind, name):
        text = sv.read_text(installed(rel))
        wanted = self.files.get(rel)
        mine = owned(self.state, kind, rel, text)
        if wanted is None and not mine:
            if text:
                self.lines.append(f"Keep the independent {name} {kind}")
                if self.state.h([kind, rel]) in self.state.old:
                    self.conflicts.append(f"The {name} {kind} changed on the station. Check it before retrying.")
            return
        self.snapshot[rel] = text
        if kind == "5066 peer list":
            before = dict(sv.peer_lines((text or "").encode()))
            after = dict(sv.peer_lines((wanted or "").encode()))
            for call in sorted(before.keys() | after.keys()):
                verb = ("Keep" if before.get(call) == after.get(call) else "Remove" if call not in after
                        else "Add" if call not in before else "Change")
                self.lines.append(f"{verb} {name} peer {call}")
                if call in before:
                    self.lines.append(f"  Active node  {before[call]}")
                if call in after and before.get(call) != after[call]:
                    self.lines.append(f"  Proposed node  {after[call]}")
        else:
            self.lines.append(f"Active {name} node address  {(text or '').strip() or '(none)'}")
        if wanted == text:
            return
        self.differences.append(f"{name} {kind}")
        if text is not None and not mine:
            self.conflicts.append(f"The installed {name} {kind} changed. Check it before retrying.")
        elif wanted is None:
            self.replace[rel] = text
            self.lines.append(f"Remove the installed {name} {kind}")

    def apply(self, confirm):
        if self.conflicts:
            raise sv.Refused(" ".join(self.conflicts))
        if self.silent is False:
            raise sv.Refused("restore radio silence on the station screen before applying changes.")
        if not confirm():
            raise sv.Refused("cancelled. Station values were not applied. Reopen setup to continue.")
        state_dir = os.path.dirname(self.state.path)
        fresh = Review(self.files, state_dir, self.api)
        if (self.snapshot != fresh.snapshot or self.status != fresh.status or self.state.old != fresh.state.old
                or fresh.conflicts or fresh.silent is False):
            raise sv.Refused("station values changed during review. Reopen setup and review them again.")
        for name, expected in self.remove.items():
            if live_book(self.api).get(name) != expected:
                raise sv.Refused("the contact changed. Reopen setup and review the address book.")
            self.api({"cmd": "book_remove", "name": name})
            if name in live_book(self.api):
                raise sv.Refused("a removed contact remains in the book. Check it on the station.")
        for name, old in self.clear.items():
            if self.api({"cmd": "identity_get", "service": name})["addresses"] != old:
                raise sv.Refused("the station address changed. Review it again.")
            self.api({"cmd": "identity_set", "service": name, "addresses": ""})
        for rel, old in self.replace.items():
            path = installed(rel)
            if os.path.islink(path) or sv.read_text(path) != old:
                raise sv.Refused("a node address or peer list changed. Reopen setup and review it again.")
            sv.write_private(os.path.join(state_dir, "restart-needed"), "Node values changed.\n")
            os.unlink(path)
        result = sv.tables(self.files, state_dir)
        return 10 if self.replace else result


def main(top, state_dir):
    try:
        files = sv.built(top)[0]
        plan = Review(files, state_dir, sv.api)
        print("REVIEW STATION CHANGES", *plan.lines, sep="\n")
        def yes():
            answer = input("Apply the listed changes, including any removals? Type Y to apply. ")
            if sv.built(top)[0] != files:
                raise sv.Refused("your files changed. Reopen setup and review them again.")
            return answer.strip().upper() == "Y"
        return plan.apply(yes)
    except sv.Refused as e:
        print(e, file=sys.stderr)
    except (KeyboardInterrupt, EOFError):
        print("Cancelled. Reopen setup to check your values.", file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError):
        print("Cannot complete the review. Check the station services and retry from setup.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
