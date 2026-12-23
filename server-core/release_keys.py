"""Keys for in-app updates — WRITTEN by `python tools/release.py keygen`, do not edit by hand.

PUBLIC_KEY   checks that an update really comes from Pisonex. The private half never
             leaves the release PC (~/.pisonex/release-key.pem).
PACKAGE_KEY  scrambles the board update package, because its download link is public.
Empty = this build cannot update itself.
"""

PUBLIC_KEY = """"""
PACKAGE_KEY = ""
