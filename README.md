# crontab

```
*/10 * * * * (/home/mbligh/deck/index; /home/mbligh/deck/download) >> /home/mbligh/.log/deck 2>&1
```

# reparse

```
./reparse Slashdot
./reparse --all
```

# download

```
./download BBC --limit 200
```

# install deps

```
apt install python3-trafilatura python3-markdownify nodejs node-jsdom
```



# Re-download existing articles

```sh
./download --source LWN --redownload --dry-run
./download --source LWN --redownload
# Optionally process a batch, then resume without re-queuing:
./download --source LWN --redownload --limit 20
./download --source LWN
```

Existing articles stay visible until fresh HTML and parsing both succeed.
Normal download runs resume any outstanding replacement work.


### Article parsers

Mozilla Readability is the default general-purpose HTML extractor. Its pinned
upstream source is included under `vendor/mozilla-readability`; install Debian's
`nodejs` and `node-jsdom` packages (no npm install). Existing structured recipes
and specialist media parsers still take precedence. Trafilatura remains an
offline fallback when Readability fails or produces no usable content.
Choose a different general parser by adding an exact hostname to
`parser_overrides` in `metadata/sites.json`, e.g.:
```json
"parser_overrides": {"www.example.com": "trafilatura"}
```
The permitted parser names are `readability` and `trafilatura`. Both produce
cooked HTML and Markdown via the same postprocessing/storage pipeline. Existing
articles are not rewritten automatically.
