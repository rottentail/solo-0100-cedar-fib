import fcntl

from .disk import create_root


class VolumeOwner:
    def __init__(self, root):
        self.root = create_root(root)
        self.lock = (self.root / "cedar.lock").open("a+b")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.lock.close()
            raise

    def close(self):
        self.lock.close()
