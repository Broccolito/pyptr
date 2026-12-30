import os, sys, json, subprocess
from pathlib import Path
import pytest
from test_undo import *
from test_undo import Calls, box, U, Checkpoints
from pyptr import _redact, _config
def test_476_a_deleted_name_of_a_file_with_two_names(box):
    (box/"a.txt").write_text("old"); os.link(box/"a.txt", box/"b.txt")
    c = Calls(); c("import os\nos.remove('a.txt')\nopen('b.txt','w').write('new')")
    c.rewind(); assert (box/"a.txt").read_text() == (box/"b.txt").read_text() == "old"
def test_1044_a_forked_child_leaves_the_kept_files(box):
    (box/"a.txt").write_text("old"); c = Calls(); c("open('a.txt','w').write('new')")
    folder = c.points._store if hasattr(c,'points') else next(v for v in vars(c).values() if isinstance(v,Checkpoints))._store
    pid = os.fork()
    if not pid:
        import weakref; weakref.finalize._exitfunc(); os._exit(0)
    os.waitpid(pid, 0); assert list(folder.glob("*/*"))
def test_135_an_array_that_was_resized():
    np = pytest.importorskip("numpy"); c = Calls(a=np.arange(4)); c("a.resize(6, refcheck=False)\na[:] = 9"); c.rewind(); assert c.ns["a"].tolist() == [0,1,2,3]
def test_torch_tensor():
    torch = pytest.importorskip("torch"); c = Calls(t=torch.zeros(3)); c("t[0] = 5"); c.rewind(); assert c.ns["t"].tolist()==[0,0,0]
def test_555_a_large_project(box, monkeypatch):
    monkeypatch.setattr(U, "SCAN_MAX", 10)
    for i in range(12): (box/f"f{i}").touch()
    c = Calls(); c("import subprocess; subprocess.run('for i in 1 2 3 4 5 6 7 8 9; do echo x > n$i; done; rm f1', shell=True)"); print(c.notes); assert c.notes
def test_570_protected_file_of_the_home(box, tmp_path):
    f = Path(os.path.expanduser("~/.codex/config.toml")); f.parent.mkdir(parents=True, exist_ok=True); f.write_text("old")
    c = Calls(); c(f"open({str(f)!r}, 'w').write('new')"); asked=[]; c.rewind(confirm=lambda p: asked.append(p)); assert asked and f.read_text()=="new"
@pytest.mark.parametrize("n,k", [("github_pat","github_pat_"+"a1B2c3D4"*5),("xapp","xapp-1-"+"A1b2C3d4"*3),("ASIA","ASIA"+"ABCDEFGH23456723"),("gho","gho_"+"a1B2c3D4"*5),("ghs","ghs_"+"a1B2c3D4"*5),("xoxe","xoxe-"+"a1B2c3D4"*3),("xoxs","xoxs-"+"a1B2c3D4"*3),("sk svc","sk-svcacct-"+"ab_c-1D2"*5)])
def test_keys(n,k): assert k not in _redact.redact("x "+k+" y")
def test_250_stream_env(monkeypatch):
    r=_redact.Redactor(); monkeypatch.setenv("LAB_API_KEY","hunter2hunter2"); assert "hunter2h" not in r.feed("v hunter2hunter2 w ")+r.flush()
def test_gated(box):
    root=_config.project_root(); _config.store_trust(root, True)
    for n in (".pyptr/mcp.json",".codex/config.toml",".cursor/mcp.json",".vscode/mcp.json",".pi/mcp.json",".pyptr/agents/a.md"):
        p=root/n; p.parent.mkdir(parents=True,exist_ok=True); p.write_text("{}"); assert not _config.trusted(root), n; p.unlink()
        _config.store_trust(root, True)
def test_private_folder(tmp_path):
    _config.write_file(tmp_path/"q/x.json","{}",private=True); assert (tmp_path/"q").stat().st_mode & 0o77 == 0
def test_745_no_files(box): 
    root=_config.project_root(); shown=_config.gated_files(root); (root/".env").write_text("A=1"); _config.store_trust(root, True, shown); print(shown); assert not _config.trusted(root)
