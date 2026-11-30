"""Domain-level errors used by the service layer."""


class ServiceError(Exception):
    """Base error carrying an HTTP status code and a user-facing message."""

    status_code = 400

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code


class AlreadyImportedError(ServiceError):
    status_code = 409


class CsvValidationError(ServiceError):
    status_code = 400


class WithdrawalError(ServiceError):
    status_code = 400
