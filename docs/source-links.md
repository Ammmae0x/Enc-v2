# Original source links in delivery results

When a job came from an HTTP(S) URL and completed delivery, the existing **Encode Complete** reply includes a clickable **Source Link**. It opens the original public media page or an ordinary public direct-file URL. A playlist item uses its own canonical page rather than the playlist root or a temporary extractor/CDN URL. The link is derived from that job's intake snapshot, so pipeline overlap cannot accidentally attach the next video's link.

![Illustrative completion card showing where Source Link appears](assets/source-link-result.svg)

This is an illustrative card, not a production screenshot. Telegram-sourced uploads, magnets, local addresses, links containing embedded credentials, signed/unknown authorization parameters or unsafe fragments do not receive a source link. The bot does not resolve or fetch the link for display, expand shorteners, or change the downloader's existing source/SSRF policy. Known public playback/identity query parameters are retained exactly, including playlist and video IDs. The existing message length limit is respected and previews remain disabled; no extra messages or new delivery destinations are created.

There is no new setting to enable this feature: the link is included automatically when safe.
