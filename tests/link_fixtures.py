import os
import unittest


def make_symlink(link, target, *, optional=False):
    try:
        link.symlink_to(target)
    except OSError as error:
        if getattr(error, "winerror", None) != 1314:
            raise
        if optional:
            return False
        raise unittest.SkipTest("This Windows account cannot create symbolic links") from error
    return True


def directory_link(link, target):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
