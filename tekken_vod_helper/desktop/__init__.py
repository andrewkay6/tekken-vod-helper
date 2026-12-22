"""Desktop-only helpers: the parts of the app that need a display.

Nothing in this package is imported by the headless backend, and importing the
package itself must stay possible without Tk, VLC or customtkinter — the GUI
dependency lives in the specific submodule that needs it.
"""
