"""A trava de entrega pode ser solta durante comandos longos (test-gate) e o simulador é serializado."""
try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import fcntl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_merge_lock
import sk_state


def locked_elsewhere(path: Path) -> bool:
    with path.open("a+") as other:
        try:
            fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(other.fileno(), fcntl.LOCK_UN)
        return False


class DeliveryReleaseTests(unittest.TestCase):
    def test_released_section_lets_others_take_the_lock_and_reacquires(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            lock = run / ".delivery.lock"
            with sk_state.delivery_lock(run):
                self.assertTrue(locked_elsewhere(lock))
                with sk_state.delivery_released(run):
                    self.assertFalse(locked_elsewhere(lock))
                self.assertTrue(locked_elsewhere(lock))
            self.assertFalse(locked_elsewhere(lock))

    def test_release_without_lock_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            with sk_state.delivery_released(Path(tmp)):
                pass

    def test_test_lock_is_shared_by_the_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            with sk_merge_lock.test_lock(repo):
                self.assertTrue(locked_elsewhere(repo / ".git" / "skipper-test-gate.lock"))
            self.assertFalse(locked_elsewhere(repo / ".git" / "skipper-test-gate.lock"))


if __name__ == "__main__":
    unittest.main()
