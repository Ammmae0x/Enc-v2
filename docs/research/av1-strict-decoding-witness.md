# Strict disposable AV1 decode witness

![Controlled malformed decoding-evidence cases](av1-strict-decoding-witness.svg)

`validate_av1_probe_output` is the existing bounded first-32-video-packets witness before disposable sample bytes can inform CRF/size probing. A zero process return code and one JSON stream were not sufficient to disambiguate repeated fields: the default decoder silently selected the last occurrence. It also accepted non-ASCII decimal digits in a string frame count, which FFprobe's numeric witness does not need.

| Controlled payload | Before | After |
|---|---|---|
| Duplicate `codec_name` h264 then av1 | accepted | rejected |
| Duplicate `nb_read_frames` 0 then 32 | accepted | rejected |
| Duplicate `streams` empty then valid | accepted | rejected |
| Non-ASCII decimal frame count | accepted | rejected |
| Positive ASCII string and integer count | accepted | accepted |

The object-pairs hook rejects all duplicate keys at any nesting level. Frame count must be a positive exact integer or positive ASCII decimal string. The existing selected primary video, codec check, bounded packet/time/stdout/stderr, cgroup headroom and watcher remain unchanged. The controlled old/new check invokes the existing validation function and reproduces all four formerly accepted cases; both healthy count representations retain parity. This is not an observed production failure and does not change the active encoder or preset.
