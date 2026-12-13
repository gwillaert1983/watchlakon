# WatchLakon

A small Sonarr-style manager for Thai lakorn series from **watchlakorn.org**.
Follow a series and WatchLakon downloads every episode, picks up new ones as they
appear, and stores them with Plex naming so Plex recognises them straight away.

The web interface works on desktop and mobile and is available in **English**, **Thai (ไทย)** and **Dutch**.

## Features

- **Discover**: recent series plus search across every series on the site.
- **Preview before adding**: clicking a cover opens a preview with the episode list.
  - *Add & follow* downloads everything and keeps watching for new episodes.
  - *Add only* adds the series without downloading anything.
- **Automatic checks**:
  - the site's RSS feed every 30 minutes
  - a full check of every followed series every 6 hours (configurable)
  - a manual **Search for new episodes** button per series, and one for all series at once
- **Episode details**:
  - duration, publication date and view count
  - available and downloaded quality
  - subtitles on disk, file size and path
  - full error message when a download failed
  - retry and re-download buttons
- **Storage status** in Settings: for each folder, whether it is a network share or local disk, whether it is writable, and how much space is free. It warns when nothing is mounted on a path, because files would then be lost when the container is recreated.
- **Temp folder monitoring**: size and leftovers of stopped downloads, with a *Clean up now* button. Leftovers and empty folders are also purged automatically every hour.
- **History**: episodes and size of the library, completed and failed downloads, a chart of GB downloaded per day, and recent downloads with size and duration.
- **Live progress** for downloads, with a configurable number of simultaneous downloads.
- **Plex layout**: `Series/Season 01/Series - S01E01.mp4`.
- **Temp folder**: downloads land in a temp folder and only move into the TV folder when complete, so Plex never sees half-finished files.
- **Subtitles**:
  - included automatically when a stream has them (watchlakorn itself rarely does)
  - optional fallback to OpenSubtitles.com
  - saved as `Series - S01E01.en.srt` next to the video

## Folders

The container uses three folders. You mount each one to a folder on your server:

| In the container | What goes there | Example on the host |
|---|---|---|
| `/data` | Database, settings, cached cover images | `/srv/watchlakon/config` |
| `/tv` | **Finished episodes.** Add this folder to Plex as a *TV Shows* library. | `/srv/media/lakorn` |
| `/downloads` | Downloads in progress. Emptied automatically when an episode is complete. | `/srv/downloads/watchlakon` |

- **Same disk:** if `/tv` and `/downloads` are on the same disk, the move at the end is instant.
- **Different disks:** this also works; the file is then copied, which takes a moment.
- **Changing the paths:** the in-container paths can be changed later under **Settings → Storage**. Normally you leave them at `/tv` and `/downloads` and change only the host side of the volume.

## Install with Docker Compose

```bash
git clone https://github.com/gwillaert1983/watchlakon.git
cd watchlakon
cp .env.example .env        # set your folders, PUID/PGID and time zone
docker compose up -d --build
```

Then open `http://<server>:8090`.

`PUID`/`PGID` should be the user that owns your media folders, so Plex can read the files and WatchLakon can write them. Run `id <username>` on the server to find them.

The container starts as root only to prepare the folders, then runs the app as `PUID:PGID`:
- **`/data` and `/downloads`:** ownership is set to `PUID:PGID`.
- **`/tv`:** only the top folder gets that owner; your existing media is never changed.
- **Missing folders:** Docker creates host folders that don't exist yet, owned by root. That is handled too.

## Install with Portainer

The image is built automatically by GitHub Actions and published as
`ghcr.io/gwillaert1983/watchlakon:latest` (amd64 and arm64).

1. **Registry (only if the image is private).** Check the visibility under the repository's *Packages* on GitHub. A public image needs no login. For a private one:
   1. Create a GitHub personal access token with the `read:packages` scope.
   2. In Portainer, open **Registries → Add registry → Custom**.
   3. Set URL `ghcr.io`, your GitHub username, and the token as password.
2. **Create the stack.** Go to **Stacks → Add stack** and choose one of these:
   - **Web editor:** paste the contents of [`docker-compose.yml`](docker-compose.yml). Remove the `build: .` line, because Portainer pulls the image.
   - **Repository:** URL `https://github.com/gwillaert1983/watchlakon`, compose path `docker-compose.yml`. For a private repository, enable authentication with your username and token.
3. **Environment variables.** Add these under *Environment variables*, with your own values:

   ```
   CONFIG_PATH=/srv/watchlakon/config
   TV_PATH=/srv/media/lakorn
   DOWNLOADS_PATH=/srv/downloads/watchlakon
   PUID=1000
   PGID=1000
   TZ=Europe/Brussels
   ```

4. **Deploy.** Click **Deploy the stack**. To update later, open the stack, click **Pull and redeploy**, and enable *Re-pull image*.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `unable to open database file` or `/data is not writable` in the logs | The container runs as a user that can't write the folder. Remove any `user:` line from the stack and use `PUID`/`PGID`, or run `chown -R <uid>:<gid>` on the host folder. |
| Container stays in *created*, Portainer shows "Request failed with status code 500" | Usually the host port is taken. Portainer itself uses 8000, so the stack maps `8090:8000`. Pick another left-hand number if 8090 is taken too. Run `docker start watchlakon` on the server to see the exact reason. |
| Plex doesn't show new episodes | Scan the library, or enable *Scan my library automatically* in Plex. |
| A download stays at a low percentage | The site's mirrors are sometimes slow; the downloader switches mirrors automatically. Check the episode details for the error message if it fails. |

## Network shares (SMB / NFS)

The TV folder can live on a NAS, for example a Synology share mounted into the container:
- **Mount point:** mount the share on **`/tv`** in the container, so the default path works. Otherwise set *Settings → TV shows folder* to the mount point.
- **User:** set **`PUID=0`** and **`PGID=0`**. An SMB mount inside a container usually shows its files as owned by root, so another user can't write. On the NAS the files still belong to the account the share logs in with.
- **Write access:** don't mount the share read-only, and give the share account write permission on the NAS.
- **Temp folder:** keep `/downloads` on local disk. Downloading is faster there, and the finished episode is copied to the share in one go.

If a folder isn't writable, the container log says so at startup.

### Mounting a Synology (or any SMB) share directly in the stack

Docker can mount the share itself, without mounting it on the host first:

```yaml
services:
  watchlakon:
    # ... as above ...
    environment:
      PUID: 1000
      PGID: 1000
    volumes:
      - /srv/watchlakon/config:/data
      - /srv/downloads/watchlakon:/downloads
      - synology_tv:/tv

volumes:
  synology_tv:
    driver: local
    driver_opts:
      type: cifs
      device: "//192.168.1.20/TV"
      o: "addr=192.168.1.20,username=srvmedia,password=${SYNO_PASSWORD},vers=3.0,uid=1000,gid=1000,file_mode=0664,dir_mode=0775"
```

- **Address:** use the NAS's **IP address**, in both `device` and `addr=`. Docker usually cannot resolve the NAS's name.
- **Share name:** the share name after the IP is case-sensitive.
- **Password:** set `SYNO_PASSWORD` as a stack environment variable in Portainer. It must not contain a comma.
- **User:** `uid`/`gid` must match `PUID`/`PGID`, so the app can write without running as root.
- **Account:** the share account needs read/write permission on the shared folder in DSM.
- **Changed settings:** Docker keeps the volume's mount options. After changing the address or password, delete the volume and redeploy.

Check **Settings → Storage status**: the TV shows folder should show *Network share · cifs* (or *nfs*) and *Writable*. If it shows a warning that nothing is mounted, the share is not attached to `/tv`.

## Plex

1. Add a library of type **TV Shows** pointing to the folder you mounted on `/tv`.
2. Use the *Plex Series* scanner with the *Plex TV Series* or *Personal Media Shows* agent. Lakorns are often not in the online databases; *Personal Media Shows* then simply uses the folder and file names.
3. Subtitles next to the video, such as `.en.srt` and `.th.srt`, are picked up automatically.

## Settings

Everything below is set in the web interface under **Settings**:

| Setting | Default | Notes |
|---|---|---|
| Language | browser language | English, ไทย, Nederlands |
| TV shows folder | `/tv` | Finished episodes |
| Temp folder | `/downloads` | Incomplete downloads |
| Simultaneous downloads | 2 | 1–10 |
| Subtitles | on, `en,th` | Language codes, comma-separated |
| OpenSubtitles | empty | API key, username and password from opensubtitles.com. Free accounts have a daily download limit. |

Environment variables set the defaults before anything has been saved in the interface:

| Variable | Default |
|---|---|
| `LIBRARY_PATH` | `/tv` |
| `TEMP_PATH` | `/downloads` |
| `CHECK_INTERVAL_HOURS` | `6` |
| `DATABASE_URL` | `sqlite:////data/watchlakon.db` |
| `COVER_CACHE` | `/data/covers` |

The OpenSubtitles password is stored in plain text in the SQLite database in `/data`. The API never sends it back to the browser.

## Running locally (development)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
DATABASE_URL=sqlite:///./data/watchlakon.db COVER_CACHE=./data/covers \
LIBRARY_PATH=$PWD/tv TEMP_PATH=$PWD/downloads \
.venv/bin/uvicorn app.main:app --reload --port 8000
```

## How it works

- watchlakorn.org has no series pages. The full episode list of every series comes from `sitemap.php`, cached for 30 minutes. A forced search skips the cache.
- New episodes are also picked up from the site's RSS feed.
- Each episode is an HLS stream; WatchLakon downloads the best quality, usually 720p.
  - **Mirrors:** segments are spread over several mirror servers, some of them very slow. The downloader switches to a fast mirror when a segment stalls.
  - **Resuming:** an interrupted download continues where it stopped.
  - **Remux:** ffmpeg, which is included in the Docker image, turns the result into an MP4 without re-encoding.
- Cover images are served through the app and cached in `/data/covers`.

## Project layout

```
app/
  main.py        FastAPI app and REST API
  scraper.py     watchlakorn.org: sitemap, RSS, stream info, episode metadata
  hls.py         HLS segment downloader with mirror fallback
  downloader.py  episode download, move from temp to library, subtitles
  scheduler.py   download queue and periodic checks (APScheduler)
  subtitles.py   stream subtitles and OpenSubtitles fallback
  database.py    SQLite models and settings
  static/index.html  single-page web interface (en / th / nl)
```

## Disclaimer

This is a personal project. Only download content you are allowed to download in your country, and respect the website's terms of use.
