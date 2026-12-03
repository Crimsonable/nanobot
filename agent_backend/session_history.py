"""Control-side session placement errors; no backend transcript interpretation."""
class SessionBusyError(RuntimeError):
    def __init__(self, bucket_id):
        super().__init__("session still has pending work")
        self.bucket_id = bucket_id
