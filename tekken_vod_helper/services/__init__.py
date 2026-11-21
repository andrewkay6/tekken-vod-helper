"""UI-independent behavior: what the application does, minus every widget and route.

A service takes plain arguments and returns plain values, so the HTTP layer, the
desktop shell and a test can all call the same code. Importing this package must keep
working with Tk, VLC, customtkinter and ``PIL.ImageTk`` blocked, must never import the
legacy ``tekken_vod_helper.app`` controller, and must never import the HTTP layer in
:mod:`tekken_vod_helper.server`: services sit under the API, not beside it.
"""
