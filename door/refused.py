# -*- coding: utf-8 -*-
class Refused(Exception):
    """A sentence for the person who asked. `code` says what it is about: "item", one photo;
    "sign-in" or "browser", nothing else will work either."""

    def __init__(self, sentence: str, code: str = "item"):
        super().__init__(sentence)
        self.code = code
