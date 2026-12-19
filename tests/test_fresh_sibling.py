# SPDX-License-Identifier: GPL-3.0-or-later
"""mARScom#4: --fresh moves a station from one published pair to the next. The index assembles every pair as a new
single-parent commit on the recorded base, so pair N+1 is never a fast-forward of pair N. No MIL-STD or STANAG
section governs deploy ancestry. Real tiny git repositories; no station, no ssh."""
import base64
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
sys.path.insert(0, HERE)

import fresh_station as fs  # noqa: E402
import suite_release  # noqa: E402

MAP = "deploy/stations/fake.map"
BRANCH = suite_release.BRANCH


def git(path, *args, ident=("t", "t@t.invalid")):
    env = dict(os.environ, GIT_AUTHOR_NAME=ident[0], GIT_AUTHOR_EMAIL=ident[1],
               GIT_COMMITTER_NAME=ident[0], GIT_COMMITTER_EMAIL=ident[1])
    return subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, check=True, env=env).stdout.strip()


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)


def read(path):
    with open(path) as fh:
        return fh.read()


class Pairs(unittest.TestCase):
    """repo_kind: "station" (greybeard-ale) or "core". Builds base B, pair N and pair N+1, both children of B."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fresh-sibling.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make(self, kind):
        """Return (saga repo, base, pair n, pair n+1); saga's HEAD and BRANCH are at n+1."""
        self.n = getattr(self, "n", 0) + 1
        saga = os.path.join(self.tmp, f"{kind}-saga{self.n}")
        git(self.tmp, "init", "-q", "-b", "main", saga)
        for f in (*fs.SENT_FILES, MAP):
            put(os.path.join(saga, f), "# base\n")
        git(saga, "add", "-A")
        git(saga, "commit", "-q", "-m", "base")
        base = git(saga, "rev-parse", "HEAD")
        subject = fs.ASSEMBLY_SUBJECT[kind]
        pairs = []
        for i in (1, 2):
            git(saga, "checkout", "-q", "--detach", base)
            put(os.path.join(saga, "tools", "pair.txt"), f"pair {i}\n")
            git(saga, "add", "-f", "--", "tools/pair.txt")
            git(saga, "commit", "-q", "-m", subject, ident=fs.ASSEMBLY_IDENT)
            pairs.append(git(saga, "rev-parse", "HEAD"))
        git(saga, "branch", "-f", BRANCH, pairs[1])
        git(saga, "checkout", "-q", "--detach", pairs[1])
        return saga, base, pairs[0], pairs[1]

    def station(self, saga, at, name="st"):
        st = os.path.join(self.tmp, f"{name}-{self.n}")
        git(self.tmp, "clone", "-q", "--no-checkout", saga, st)
        git(st, "remote", "remove", "origin")
        git(st, "checkout", "-q", "--detach", at)
        return st

    def facts(self, st):
        return lambda sha: fs.commit_facts(st, sha)

    def plan_station(self, saga, st, base):
        sib = {"base": base, "facts": self.facts(st)}
        sha, bundle, switch = fs.deploy_commit(saga, git(st, "rev-parse", "HEAD"), MAP, sibling=sib)
        return sha, bundle, switch, sib

    def plan_core(self, saga, st, base, repo=fs.CORE_REPO):
        sib = {"base": base, "facts": self.facts(st)}
        sha, bundle, ref = fs.core_commit(saga, git(st, "rev-parse", "HEAD"), BRANCH, repo=repo, sibling=sib)
        return sha, bundle, ref, sib

    def commit(self, repo, sha, frm, bundle, ref, base):
        return {"repo": repo, "sha": sha, "from": frm, "ref": ref, "sibling": base,
                "bundle": base64.b64encode(bundle).decode()}


class StationSide(Pairs):
    def test_next_pair_deploys_over_previous_and_station_move_logs(self):
        saga, base, n, n1 = self.make("station")
        st = self.station(saga, n)
        sha, bundle, switch, sib = self.plan_station(saga, st, base)
        self.assertEqual((sha, switch, sib.get("moved")), (n1, False, True))
        # a full bundle of the target, not a thin one over the station's head
        bp = os.path.join(self.tmp, "t.bundle")
        with open(bp, "wb") as fh:
            fh.write(bundle)
        self.assertEqual(git(saga, "bundle", "verify", bp).count("requires"), 0)
        c = self.commit(fs.DEPLOY_REPO, sha, n, bundle, "HEAD", base)
        fs.take_commit(st, c, "fresh-test.bundle")
        self.assertEqual(git(st, "rev-parse", "HEAD"), n)  # checked, not moved
        said = []
        fs.move_sibling(st, c, said.append)
        self.assertEqual(git(st, "rev-parse", "HEAD"), n1)
        self.assertEqual(said, [f"moved from sibling pair {n[:12]} to {n1[:12]} (same base {base[:12]})"])
        self.assertEqual(read(os.path.join(st, "tools", "pair.txt")), "pair 2\n")

    def test_extra_local_commit_refuses(self):
        saga, base, n, n1 = self.make("station")
        st = self.station(saga, n)
        put(os.path.join(st, "local.txt"), "x\n")
        git(st, "add", "local.txt")
        git(st, "commit", "-q", "-m", "local")
        with self.assertRaises(fs.Refused):
            self.plan_station(saga, st, base)

    def test_different_base_refuses(self):
        saga, base, n, n1 = self.make("station")
        st = self.station(saga, n)
        other = git(saga, "commit-tree", "-p", base, "-m", "other", "HEAD^{tree}")
        with self.assertRaises(fs.Refused):
            fs.deploy_commit(saga, n, MAP, sibling={"base": other, "facts": self.facts(st)})

    def test_non_assembly_child_of_base_refuses(self):
        saga, base, n, n1 = self.make("station")
        git(saga, "checkout", "-q", "--detach", base)
        put(os.path.join(saga, "tools", "hand.txt"), "h\n")
        git(saga, "add", "tools/hand.txt")
        git(saga, "commit", "-q", "-m", "hand made")
        hand = git(saga, "rev-parse", "HEAD")
        st = self.station(saga, hand)
        git(saga, "checkout", "-q", "--detach", n1)
        with self.assertRaises(fs.Refused):
            self.plan_station(saga, st, base)
        # an assembly subject under the wrong identity is not an assembly either
        git(saga, "checkout", "-q", "--detach", base)
        put(os.path.join(saga, "tools", "forged.txt"), "f\n")
        git(saga, "add", "tools/forged.txt")
        git(saga, "commit", "-q", "-m", fs.ASSEMBLY_SUBJECT["station"])
        st2 = self.station(saga, git(saga, "rev-parse", "HEAD"), "st2")
        git(saga, "checkout", "-q", "--detach", n1)
        with self.assertRaises(fs.Refused):
            self.plan_station(saga, st2, base)

    def test_unknown_station_head_refuses(self):
        saga, base, n, n1 = self.make("station")
        st = self.station(saga, n)
        with self.assertRaises(fs.Refused):
            fs.deploy_commit(saga, "1" * 40, MAP, sibling={"base": base, "facts": self.facts(st)})

    def test_no_receipt_means_no_sibling_move(self):
        saga, base, n, n1 = self.make("station")
        with self.assertRaises(fs.Refused):
            fs.deploy_commit(saga, n, MAP)

    def test_dirty_station_refuses_and_nothing_moves(self):
        saga, base, n, n1 = self.make("station")
        st = self.station(saga, n)
        sha, bundle, _, _ = self.plan_station(saga, st, base)
        put(os.path.join(st, "tools", "pair.txt"), "edited\n")
        c = self.commit(fs.DEPLOY_REPO, sha, n, bundle, "HEAD", base)
        with self.assertRaises(fs.Refused):
            fs.take_commit(st, c, "fresh-test.bundle")
        self.assertEqual(read(os.path.join(st, "tools", "pair.txt")), "edited\n")
        # reset --keep never discards a change even if take_commit were bypassed
        git(st, "fetch", "-q", "--no-tags", "--", saga, n1)
        with self.assertRaises(fs.Failed):
            fs.move_checkout(st, n1, fs.DEPLOY_REPO, sibling=True)
        self.assertEqual(read(os.path.join(st, "tools", "pair.txt")), "edited\n")

    def test_station_side_rechecks_what_the_payload_claims(self):
        saga, base, n, n1 = self.make("station")
        st = self.station(saga, n)
        sha, bundle, _, _ = self.plan_station(saga, st, base)
        # a payload naming another base, or a head with a local commit, is refused on the station
        c = self.commit(fs.DEPLOY_REPO, sha, n, bundle, "HEAD", "2" * 40)
        with self.assertRaises(fs.Refused):
            fs.take_commit(st, c, "fresh-test.bundle")
        put(os.path.join(st, "local.txt"), "x\n")
        git(st, "add", "local.txt")
        git(st, "commit", "-q", "-m", "local")
        head = git(st, "rev-parse", "HEAD")
        c = self.commit(fs.DEPLOY_REPO, sha, head, bundle, "HEAD", base)
        with self.assertRaises(fs.Refused):
            fs.take_commit(st, c, "fresh-test.bundle")
        # no sibling field: the forward-only rule is unchanged
        c = dict(self.commit(fs.DEPLOY_REPO, sha, n, bundle, "HEAD", base))
        del c["sibling"]
        st2 = self.station(saga, n, "st2")
        with self.assertRaises(fs.Refused):
            fs.take_commit(st2, c, "fresh-test.bundle")


class CoreSide(Pairs):
    def check_core(self, repo):
        saga, base, n, n1 = self.make("core")
        st = self.station(saga, n, "core-st")
        sha, bundle, ref, sib = self.plan_core(saga, st, base, repo)
        self.assertEqual((sha, ref, sib.get("moved")), (n1, f"refs/heads/{BRANCH}", True))
        c = self.commit(repo, sha, n, bundle, ref, base)
        fs.take_commit(st, c, "fresh-test-core.bundle")
        fs.move_checkout(st, sha, repo, sibling=True)
        self.assertEqual(git(st, "rev-parse", "HEAD"), n1)

    def test_core_and_draws_worktree_deploy_next_pair(self):
        self.check_core(fs.CORE_REPO)
        self.check_core(fs.DRAWS_REPO)

    def test_core_refusals_unchanged(self):
        saga, base, n, n1 = self.make("core")
        st = self.station(saga, n, "core-st")
        put(os.path.join(st, "local.txt"), "x\n")
        git(st, "add", "local.txt")
        git(st, "commit", "-q", "-m", "local")
        with self.assertRaises(fs.Refused):  # extra local commit
            self.plan_core(saga, st, base)
        st2 = self.station(saga, n, "core-st2")
        with self.assertRaises(fs.Refused):  # different base
            self.plan_core(saga, st2, "3" * 40)
        git(saga, "checkout", "-q", "--detach", base)
        put(os.path.join(saga, "hand.txt"), "h\n")
        git(saga, "add", "hand.txt")
        git(saga, "commit", "-q", "-m", "hand made")
        st3 = self.station(saga, git(saga, "rev-parse", "HEAD"), "core-st3")
        with self.assertRaises(fs.Refused):  # non-assembly sibling
            self.plan_core(saga, st3, base)
        with self.assertRaises(fs.Refused):  # no receipt
            fs.core_commit(saga, n, BRANCH)

    def test_a_plain_fast_forward_still_uses_a_thin_bundle(self):
        saga, base, n, n1 = self.make("core")
        st = self.station(saga, base, "core-st")
        sib = {"base": base, "facts": self.facts(st)}
        sha, bundle, _ = fs.core_commit(saga, base, BRANCH, sibling=sib)
        self.assertEqual(sha, n1)
        self.assertNotIn("moved", sib)


class Plan(unittest.TestCase):
    def test_validate_plan_accepts_only_a_recorded_sibling_move(self):
        data = {"commit": "a" * 40, "base": "b" * 40, "core_commit": "c" * 40, "core_base": "d" * 40}
        ok = [{"repo": "greybeard-ale", "sha": data["commit"], "from": "e" * 40, "sibling": data["base"]},
              {"repo": "phoenix_nest_mars", "sha": data["core_commit"], "from": "e" * 40, "sibling": data["core_base"]},
              {"repo": "draws", "sha": data["core_commit"], "from": "e" * 40, "sibling": data["core_base"]}]
        suite_release.validate_plan(data, ok)
        for bad in (dict(ok[0], sibling="f" * 40), {k: v for k, v in ok[0].items() if k != "sibling"},
                    dict(ok[0], public_switch=True), dict(ok[0], sha="9" * 40)):
            with self.assertRaises(ValueError):
                suite_release.validate_plan(data, [bad, *ok[1:]])


if __name__ == "__main__":
    unittest.main()
