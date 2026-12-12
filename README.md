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
apt install python3-trafilatura python3-markdownify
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
