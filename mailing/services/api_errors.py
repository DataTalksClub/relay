class ApiValidationError(Exception):
    def __init__(self, errors, *, status_code=400, message=None):
        self.errors = errors
        self.status_code = status_code
        self.message = message
        super().__init__("api_validation_error")
