# Showcase website

The static showcase and user guide live in `site/`. GitHub Pages serves them at
<https://liauto-siada.github.io/siada-cli/>.

In **Settings → Pages → Build and deployment → Source**, select **GitHub Actions**
once before deploying. The [Deploy website workflow](../.github/workflows/pages.yml)
publishes `site/` and the two `scripts/install-browser.*` files used by older
extensions. Keep these URLs available when migrating from `gh-pages`.

## Preview

From the repository root, render the site into a new temporary directory.
The build replaces `__CLI_VERSION__` in HTML and JavaScript with the stable
version, including both languages and the pinned installation command.

```bash
preview=$(mktemp -d)
tag=$(gh api repos/liauto-siada/siada-cli/releases/latest --jq .tag_name)
python3 scripts/build_website.py "$tag" "$preview/site"
python3 -m http.server 8765 --directory "$preview/site" --bind 127.0.0.1
```

Open <http://127.0.0.1:8765/>. The site uses relative links so the same pages work
under GitHub Pages' `/siada-cli/` path.

## Video optimization

The showcase videos use H.264 MP4 for browser compatibility. Keep their original
1920 × 1080 resolution and 60 fps when optimizing them so small UI text and
scrolling remain readable. The current website copies use `libx264`, the `slow`
preset, CRF 20, and `+faststart`.

To make a candidate from an original recording:

```bash
ffmpeg -i original.mp4 -map 0:v:0 -map '0:a?' \
  -c:v libx264 -preset slow -crf 20 -c:a copy \
  -movflags +faststart candidate.mp4
```

This is lossy compression. Compare text, captions, and motion with the original,
check the duration and frame count, and confirm the candidate is smaller before
replacing a file in `site/assets/`. Retain originals separately and use them for
future encodes; repeatedly encoding an optimized copy compounds quality loss.
Faststart moves the MP4 index before the media data to help playback start
earlier, without changing picture quality.

The homepage defers video sources using `data-src`. The hero video starts loading
when its play button is clicked. Other videos receive their source addresses
when they come within 300 pixels of the viewport. Scrolling attaches addresses
without calling `load()`; activating a demo's play button starts loading and
reveals the native controls. All videos retain `preload="none"`, which browsers
treat as a hint.
Browsers without `IntersectionObserver` receive the addresses immediately, with
the same play buttons. If JavaScript is disabled, download links remain
available. Posters load normally.

Playback error messages appear only after loading has been requested and update
when the visitor switches between Chinese and English.

## Publish an update

Merge changes to `site/`, the site builder, the two installer scripts or
`pages.yml` into `main` to deploy. Each build reads the latest stable GitHub
Release. To redeploy independently, select **Actions → Deploy website → Run
workflow** on `main`, or run

```bash
gh workflow run pages.yml -R liauto-siada/siada-cli --ref main
```

## CLI releases

Run **Publish to PyPI** on `main` with an existing tag such as `v1.7.43`.
The tagged commit must belong to `main` and match the CLI version in
`pyproject.toml`. Provide optional Markdown highlights in `notes` or leave
them empty for generated release notes. Select `test` to upload only to
TestPyPI. Leaving it unchecked publishes to production.

After a successful production upload, the workflow creates a GitHub Release
and calls **Deploy website** for stable versions. Alpha, beta and RC tags
create prereleases and leave the site unchanged. Chrome extensions are
distributed independently. If a release or deployment fails after upload,
choose **Re-run failed jobs** to avoid uploading the same distribution again.
You can also run **Deploy website** alone to retry a deployment.

After deployment, check the homepage, all user-guide pages, language switching,
and video playback at the public URL.