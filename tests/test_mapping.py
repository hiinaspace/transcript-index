"""Pure parts of the session -> project mapping. Synthetic names only."""

from collections import Counter

from tix import mapping as M


def norm(s):
    return s.lower().replace("_", "-")


ALIASES = {"alpha": "alpha", "beta-sim": "beta", "prim": "gamma", "org": "org-system"}


def test_canon_rewrites_other_hosts_homes(monkeypatch):
    monkeypatch.setattr(M, "HOME_ALIASES", ("/home/agent/", "/home/a/", "/home/alice/"))
    assert M.canon("/home/a/notes/x.md", "/home/alice") == "/home/alice/notes/x.md"
    assert M.canon("/home/agent/code/a", "/home/alice") == "/home/alice/code/a"
    assert M.canon("/home/alice/code/a", "/home/a") == "/home/a/code/a"
    assert M.canon("/tmp/x", "/home/alice") == "/tmp/x"


def test_dir_project_exact_prefix_and_parent():
    assert M.dir_project("alpha", ALIASES, norm, {}) == "alpha"
    assert M.dir_project("prim-gw", ALIASES, norm, {}) == "gamma"  # 4-letter alias plus dash
    assert M.dir_project("org-web", ALIASES, norm, {}) is None  # 3-letter alias never prefixes
    assert M.dir_project("primer", ALIASES, norm, {}) is None  # needs the dash
    assert M.dir_project("scratch", ALIASES, norm, {"scratch": "beta_sim"}) == "beta"
    assert M.dir_project("loop-a", ALIASES, norm, {"loop-a": "loop-b", "loop-b": "loop-a"}) is None


def test_dir_project_longest_alias_wins():
    al = {"beta": "short", "beta-sim": "long"}
    assert M.dir_project("beta-sim-review", al, norm, {}) == "long"


def test_worktree_parents(tmp_path):
    (tmp_path / "main" / ".git").mkdir(parents=True)
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / ".git").write_text(f"gitdir: {tmp_path}/main/.git/worktrees/wt\n")
    (tmp_path / "plain").mkdir()
    assert M.worktree_parents(str(tmp_path)) == {"wt": "main"}
    assert M.worktree_parents(str(tmp_path / "missing")) == {}


def test_report_links_needs_one_owner(tmp_path):
    (tmp_path / "projects" / "alpha").mkdir(parents=True)
    (tmp_path / "projects" / "alpha.md").write_text(
        "see reports/r-one/report.md and reports/shared"
    )
    (tmp_path / "projects" / "alpha" / "history.md").write_text("[x](../reports/r-two.md)")
    (tmp_path / "projects" / "beta.md").write_text("reports/shared")
    got = M.report_links(tmp_path, ["alpha", "beta"])
    assert got == {"r-one": "alpha", "r-two": "alpha"}  # "shared" has two owners


def test_path_votes():
    paths = Counter(
        {
            "/h/code/prim-gw/src/a.rs": 5,
            "/h/code/unknown/x": 9,
            "/h/org/reports/r-one/report.md": 2,
            "/h/org/reports/beta-sim-speed/report.md": 1,
            "/h/org/ideas/some-idea.md": 4,
            "/h/org/ideas/not-an-idea.md": 4,
            "/h/org/queue/items/q.md": 7,
        }
    )
    v = M.path_votes(
        paths, "/h/org", ["/h/code"], ALIASES, norm, {}, {"r-one": "alpha"}, {"some-idea"}
    )
    assert v["worktree"] == Counter({"gamma": 5})
    assert v["report"] == Counter({"alpha": 2, "beta": 1})
    assert v["idea"] == Counter({"some-idea": 4})
