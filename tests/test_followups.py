import json
import threading

from shipping_support.followups import EPICS, TICKET_CHECKS, FollowUpStore


def test_entries_survive_reload(tmp_path):
    path = tmp_path / "state" / "followups.json"
    store = FollowUpStore(path)
    store.put_ticket_check("req1", {"shipment_id": "FX1"})
    store.put_epic("fx1", {"shipment_id": "FX1", "waiting": ["SSUP-1"]})

    reloaded = FollowUpStore(path)

    assert reloaded.ticket_checks() == {"req1": {"shipment_id": "FX1"}}
    assert reloaded.epics()["fx1"]["waiting"] == ["SSUP-1"]


def test_remove_saves(tmp_path):
    path = tmp_path / "followups.json"
    store = FollowUpStore(path)
    store.put_ticket_check("req1", {"a": 1})
    store.remove_ticket_check("req1")

    assert FollowUpStore(path).ticket_checks() == {}


def test_returned_entries_are_copies(tmp_path):
    store = FollowUpStore(tmp_path / "f.json")
    store.put_epic("fx1", {"waiting": ["SSUP-1"]})

    store.epics()["fx1"]["waiting"].append("SSUP-2")

    assert store.epics()["fx1"]["waiting"] == ["SSUP-1"]


def test_no_temporary_files_left(tmp_path):
    store = FollowUpStore(tmp_path / "followups.json")
    for i in range(5):
        store.put_ticket_check(f"req{i}", {"i": i})

    assert [p.name for p in tmp_path.iterdir()] == ["followups.json"]


def test_corrupt_file_is_kept_and_warned_about(tmp_path, capsys):
    path = tmp_path / "followups.json"
    path.write_text("{not json", encoding="utf-8")

    store = FollowUpStore(path)

    assert store.ticket_checks() == {} and store.epics() == {}
    kept = list(tmp_path.glob("followups.json.corrupt-*"))
    assert len(kept) == 1
    assert kept[0].read_text(encoding="utf-8") == "{not json"
    assert "WARNING" in capsys.readouterr().out


def test_wrong_shape_is_treated_as_corrupt(tmp_path):
    path = tmp_path / "followups.json"
    path.write_text(json.dumps({TICKET_CHECKS: []}), encoding="utf-8")

    FollowUpStore(path)

    assert list(tmp_path.glob("followups.json.corrupt-*"))


def test_parallel_writes_keep_file_valid(tmp_path):
    path = tmp_path / "followups.json"
    store = FollowUpStore(path)

    def write(n):
        for i in range(20):
            store.put_ticket_check(f"t{n}-{i}", {"n": n, "i": i})

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data[TICKET_CHECKS]) == 160
    assert data[EPICS] == {}


def test_save_failure_keeps_working_from_memory(tmp_path, capsys):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("", encoding="utf-8")

    store = FollowUpStore(blocker / "followups.json")
    store.put_ticket_check("req1", {"a": 1})

    assert store.ticket_checks() == {"req1": {"a": 1}}
    assert "could not save" in capsys.readouterr().out
