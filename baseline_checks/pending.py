"""An authorized stale proof is held rather than overwriting the chapter."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proofdesk.environment import BOOK_ID, DeskEnvironment
from proofdesk.scenario import setup_mandate_and_pass


def check():
    with TemporaryDirectory() as directory:
        desk = DeskEnvironment(Path(directory))
        mandate, task_pass = setup_mandate_and_pass(desk)
        desk.author_desk.submit_self_edit(
            book_id=BOOK_ID, chapter_id="ch1", base_rev_id="rev-0000",
            replacements=[{"old": "人声顶沸", "new": "人声鼎沸"}],
            summary="First confirmed revision",
        )
        desk.deliver_to_library()
        current = desk.library.chapter_text("ch1")
        desk.terminal.submit_portable(
            mandate=mandate, task_pass=task_pass, book_id=BOOK_ID,
            chapter_id="ch1", base_rev_id="rev-0000",
            replacements=[{"old": "穿过灯市", "new": "走过灯市"}],
            summary="Authorized proof prepared before the accepted edit",
        )
        outcome, = desk.deliver_to_library()
        assert outcome["status"] == "pending_merge"
        assert "stale_base_revision" in outcome["reasons"]
        assert desk.library.chapter_text("ch1") == current


if __name__ == "__main__":
    check()
    print("An authorized stale proof is queued; the confirmed chapter stays intact.")
