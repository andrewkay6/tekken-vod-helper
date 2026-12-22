# Desktop window mockups

One mockup per legacy Tk window, kept to the same shape, for review before screen packets.

Render with the Electron from prototypes/electron-poc:

    ln -s /srv/projects/tekken-vod-helper/portraits portraits   # gitignored art
    xvfb-run -a ../electron-poc/node_modules/.bin/electron render.js mockups.html OUTDIR overlay:01 vod:02 upload:03 bracket:04 settings:05 character:06 matchjson:07 recover:08 ytmatch:09 --no-sandbox
