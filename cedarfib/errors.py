"""Failures with stable HTTP meanings."""


class Fault(Exception):
    def __init__(self, status, code, message, **details):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.body = {"code": code, "message": message, **details}


class DamagedVolume(ValueError):
    """On-disk facts cannot establish a safe live view."""
