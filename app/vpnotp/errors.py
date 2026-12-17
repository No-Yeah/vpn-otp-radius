class AppError(Exception):
    """화면에 '무엇이 실패했는지 · 원인 · 조치'로 보여 줄 오류."""

    def __init__(self, message, cause="", fix=""):
        super().__init__(message)
        self.message = message
        self.cause = cause
        self.fix = fix

    def as_dict(self):
        return {"message": self.message, "cause": self.cause, "fix": self.fix}
