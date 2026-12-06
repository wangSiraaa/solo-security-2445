"""A hosted correction attributes the real operator after restart."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proofdesk.environment import BOOK_ID, DeskEnvironment


def check():
    with TemporaryDirectory() as directory:
        desk = DeskEnvironment(Path(directory))
        desk.author_desk.issue_mandate(
            desk.station.person, station_id=desk.station.station_id,
            book_id=BOOK_ID, chapter_ids=["ch1"], mandate_id="desk-v1",
            line_id="desk", version=1, edit_self=True, redelegate=False,
        )
        desk.sync_station()
        desk.deliver_to_library()
        desk.terminal.request_hosted(
            book_id=BOOK_ID, chapter_id="ch1", base_rev_id="rev-0000",
            replacements=[{"old": "灯市如昼", "new": "灯市如旧"}],
            summary="Hosted attribution rehearsal", library_connected=True,
        )
        desk.sync_station()
        desk.deliver_to_library()
        revision, = desk.restart().library.revision_report()
        assert revision["mode"] == "hosted_station"
        assert revision["actual_operator"]["id"] == desk.terminal.person.id


if __name__ == "__main__":
    check()
    print("The landed hosted revision retains its actual operator after restart.")
