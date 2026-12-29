use crate::{
    bot_actions::Actions,
    queue_admin::{logical_value, write_store},
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value as V, json};
use std::sync::LazyLock;
static STEPS: LazyLock<V> = LazyLock::new(|| {
    json!({
    "screensrc":["screenshot_source",["original","encoded"]],"sheetsrc":["contact_sheet_source",["original","encoded"]],
    "stall":["stall_timeout_sec",[0,180,300,600,900]],
    "disk":["disk_min_free_gb",[0,1,2,5,10]],
    "targets":["upload_targets",[["telegram"],["turbo"],["telegram","turbo"]]],
    "nice":["ffmpeg_nice",[0,5,10,15]],
    "cooldown":["inter_job_cooldown_sec",[0,10,15,30,60]],
    "gfconc":["getfile_concurrency",[1,2,3,4]],
    "hdr":["hdr_mode",["auto","hable","mobius","preserve","off"]],
    "largerout":["larger_output_policy",["warn","upload_original","off"]],
    "smartaudio":["smart_audio_policy",["off","copy_compact","copy_and_surround"]],
    "acrf":["adaptive_crf_mode",["off","nudge","nudge_or_skip"]],
    "nightpre":["night_preset_name",["","hevc720_10bit","anime10","hevc720_fast"]],
    "nightwin":["night_window",["01:00-08:00","00:00-06:00","23:00-07:00","02:00-09:00"]],
    "pfmax":["cache_dl_max_items",[1,2,3,4,5]]
    })
});
const FLAGS: &[(&str, &str)] = &[
    ("cleanname", "clean_name"),
    ("spoiler", "spoiler_mode"),
    ("group", "groupenc"),
    ("reusevar", "reuse_exact_variant"),
    ("cleanmeta", "clean_metadata"),
    ("split2g", "auto_split_2gb"),
    ("cachedl", "cache_dl"),
    ("uav", "upload_as_video"),
    ("aimd", "getfile_adaptive"),
    ("cgtune", "auto_cgroup_tune"),
    ("overlap", "pipeline_overlap"),
    ("caption", "caption_as_filename"),
    ("anilist", "anilist"),
    ("wm", "watermark_enabled"),
];
fn plain(s: &str) -> Result<&str> {
    ensure!(
        s.len() <= 1024 && !s.chars().any(|c| c.is_control() && c != '\n') && !s.contains("://")
    );
    Ok(s)
}
fn switch(current: &V, raw: &str) -> Result<bool> {
    Ok(match raw.trim().to_lowercase().as_str() {
        "toggle" => current != true,
        "on" | "enable" | "1" | "true" => true,
        "off" | "disable" | "0" | "false" => false,
        _ => anyhow::bail!("expected on/off"),
    })
}
fn next(key: &str, current: &V) -> Result<(&'static str, V)> {
    let step = &STEPS[key];
    let options = step[1].as_array().context("unknown step")?;
    let pos = options
        .iter()
        .position(|v| v == current)
        .map_or(0, |n| (n + 1) % options.len());
    Ok((step[0].as_str().unwrap(), options[pos].clone()))
}
pub(crate) fn mux(raw: &str) -> Result<V> {
    let args = raw.split_whitespace().collect::<Vec<_>>();
    ensure!(args.len() <= 32 && !args.is_empty() && args.len().is_multiple_of(2));
    for pair in args.as_chunks::<2>().0 {
        let (flag, value) = (pair[0], pair[1]);
        ensure!(
            flag.len() < 48
                && value.len() < 160
                && flag
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"-:".contains(&c))
        );
        let root = flag.split(':').next().unwrap();
        ensure!(match root {
            "-map" =>
                value.starts_with("0:")
                    && value
                        .bytes()
                        .all(|c| c.is_ascii_digit() || b"vasV:?".contains(&c)),
            "-metadata" =>
                value.contains('=')
                    && value.starts_with(['l', 't'])
                    && !value.contains(['/', char::from(92)]),
            "-disposition" => matches!(value, "default" | "forced" | "0" | "original" | "comment"),
            _ => false,
        });
    }
    Ok(json!(args))
}
fn encoding_args(raw: &str) -> Result<V> {
    let mut args = raw.split_whitespace().peekable();
    let mut opts = json!({});
    if args.peek() == Some(&"ffmpeg") {
        args.next();
    }
    while let Some(flag) = args.next() {
        if matches!(flag, "{}" | "\"{}\"" | "-y") {
            continue;
        }
        let v = args.next().context("missing value")?;
        match flag {
            "-i" => ensure!(matches!(v, "{}" | "\"{}\"")),
            "-c:v" | "-vcodec" => {
                opts["codec"] = json!(match v {
                    "libx264" => "avc",
                    "libx265" => "hevc",
                    "libsvtav1" => "av1",
                    _ => anyhow::bail!("unknown codec"),
                })
            }
            "-crf" => opts["crf"] = json!(v.parse::<u8>()?),
            "-vf" => {
                opts["height"] = json!(
                    v.strip_prefix("scale=-2:")
                        .context("scale")?
                        .parse::<u32>()?
                )
            }
            _ => anyhow::bail!("unsupported parameter"),
        }
    }
    ensure!(!opts.as_object().unwrap().is_empty());
    crate::encode::from_metadata(&json!({"studio":opts}))?;
    Ok(opts)
}
pub fn apply(meta: &mut V, settings: &V) {
    if !meta.is_object() {
        *meta = json!({})
    }
    if meta["studio"].is_null() && settings["encoder_options"].is_object() {
        meta["studio"] = settings["encoder_options"].clone()
    }
    if meta["preset"].is_null() && settings["active_preset"].is_string() {
        meta["preset"] = settings["active_preset"].clone()
    }
    if meta["mux_args"].is_null()
        && let Some(args) = settings["mux_args"].as_array()
    {
        let args = args
            .iter()
            .filter_map(V::as_str)
            .collect::<Vec<_>>()
            .join(" ");
        if let Ok(args) = mux(&args) {
            meta["mux_args"] = args
        }
    }
    if settings["watermark_enabled"] == true && settings["watermark_text"].is_string() {
        meta["watermark_text"] = settings["watermark_text"].clone()
    }
}
impl Actions<'_> {
    pub(crate) async fn prefs(&mut self, op: &str, args: &str) -> Result<String> {
        let head = self.db.local.current().await?;
        let mut values = logical_value(self.db, &head, "overrides")
            .await
            .map_err(|_| anyhow::anyhow!("storage unavailable"))?;
        if values.is_null() {
            values = json!({})
        }
        ensure!(values.is_object());
        let (sub, rest) = args.split_once(' ').unwrap_or((args, ""));
        let (key, new) = match op {
            "step" => {
                let name = STEPS[args][0].as_str().context("unknown option")?;
                let (k, v) = next(args, &values[name])?;
                (k, Some(v))
            }
            "flag" | "allowgroupenc" | "spoiler_cmd" | "discap" => {
                let (short, raw) = match op {
                    "allowgroupenc" => ("group", args),
                    "spoiler_cmd" => ("spoiler", args),
                    _ => (sub, rest),
                };
                let key = FLAGS
                    .iter()
                    .find(|(k, _)| *k == short)
                    .context("unknown toggle")?
                    .1;
                if key == "watermark_enabled" && values["watermark_text"].is_null() {
                    anyhow::bail!("set watermark first")
                }
                (
                    key,
                    if raw.is_empty() {
                        None
                    } else {
                        Some(json!(switch(&values[key], raw)?))
                    },
                )
            }
            "watermark_cmd" => match sub {
                "text" => {
                    ensure!(!rest.is_empty() && rest.chars().count() <= 120);
                    values["watermark_enabled"] = json!(true);
                    ("watermark_text", Some(json!(plain(rest)?)))
                }
                "on" | "off" => {
                    ensure!(values["watermark_text"].is_string());
                    ("watermark_enabled", Some(json!(sub == "on")))
                }
                "clear" => {
                    values["watermark_enabled"] = json!(false);
                    ("watermark_text", Some(V::Null))
                }
                _ => ("watermark_text", None),
            },
            "capfmt_cmd" => match sub {
                "set" => {
                    ensure!(!rest.is_empty());
                    ("caption_template", Some(json!(plain(rest)?)))
                }
                "reset" => ("caption_template", Some(V::Null)),
                "test" => {
                    let t = if rest.is_empty() {
                        values["caption_template"].as_str().unwrap_or("{filename}")
                    } else {
                        plain(rest)?
                    };
                    let s = t
                        .replace("{filename}", "sample.mkv")
                        .replace("{title}", "Sample")
                        .replace("{codec}", "hevc");
                    return Ok(format!("{} UTF-16 units\n{s}", s.encode_utf16().count()));
                }
                _ => ("caption_template", None),
            },
            "change" => ("encoder_options", Some(encoding_args(args)?)),
            "testcmd_cmd" => return Ok(encoding_args(args)?.to_string()),
            "check" => ("encoder_options", None),
            "reffmpeg" => ("encoder_options", Some(V::Null)),
            "get_mux_args" => ("mux_args", None),
            "set_mux_args" => (
                "mux_args",
                Some(if matches!(args, "off" | "reset") {
                    V::Null
                } else {
                    mux(plain(args)?)?
                }),
            ),
            "custom_rename" => (
                "custom_rename",
                match args {
                    "" | "-c" => None,
                    "-d" | "-r" => Some(V::Null),
                    _ => Some(json!(plain(args)?)),
                },
            ),
            "v_auto_rename" => ("rename_rules", None),
            "auto_rename" | "del_auto_rename" => {
                let mut rules = values["rename_rules"]
                    .as_object()
                    .cloned()
                    .unwrap_or_default();
                if op == "auto_rename" {
                    let parts = plain(args)?.split('|').map(str::trim).collect::<Vec<_>>();
                    ensure!(
                        (2..=4).contains(&parts.len())
                            && !parts[0].is_empty()
                            && !parts[1].is_empty()
                            && rules.len() < 128
                    );
                    rules.insert(parts[0].to_lowercase(), json!(&parts[1..]));
                } else {
                    ensure!(rules.remove(&args.trim().to_lowercase()).is_some())
                }
                ("rename_rules", Some(V::Object(rules)))
            }
            "filter_" => ("name_filter", Some(json!(plain(args)?))),
            "vfilter" => ("name_filter", None),
            "rmfilter" => ("name_filter", Some(V::Null)),
            "window_cmd" => {
                if !args.is_empty() {
                    ensure!(valid_window(args))
                }
                ("night_window", (!args.is_empty()).then(|| json!(args)))
            }
            "active_preset" => {
                ensure!(self.web.lock().unwrap().has_preset(args));
                ("active_preset", Some(json!(args)))
            }
            _ => anyhow::bail!("unknown preference"),
        };
        if let Some(value) = new {
            values[key] = value;
            write_store(self.db, self.web, "overrides", &values)
                .await
                .map_err(|_| anyhow::anyhow!("write failed"))?;
        }
        Ok(format!("{key} = {}", values[key])
            .chars()
            .take(3500)
            .collect())
    }
}
fn valid_window(raw: &str) -> bool {
    let Some((a, b)) = raw.split_once('-') else {
        return false;
    };
    a != b
        && [a, b].iter().all(|t| {
            t.len() == 5
                && t.split_once(':').is_some_and(|(h, m)| {
                    h.len() == 2
                        && h.parse::<u8>().is_ok_and(|v| v < 24)
                        && m.parse::<u8>().is_ok_and(|v| v < 60)
                })
        })
}
pub async fn merge(db: &enc_state::storage::State, meta: &mut V) -> Result<()> {
    let head = db.local.current().await?;
    let settings = logical_value(db, &head, "overrides")
        .await
        .map_err(|_| anyhow::anyhow!("storage unavailable"))?;
    apply(meta, &settings);
    Ok(())
}
pub fn clean_name(s: &str) -> String {
    s.split_whitespace()
        .filter(|v| !v.starts_with('@') && !v.contains("://") && !v.starts_with("www."))
        .collect::<Vec<_>>()
        .join(" ")
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn settings() {
        for key in STEPS.as_object().unwrap().keys() {
            let (k, v) = next(key, &V::Null).unwrap();
            assert_ne!(next(key, &v).unwrap().1, v);
            assert!(!k.is_empty());
        }
        for (_, k) in FLAGS {
            assert!(switch(&V::Null, "on").unwrap());
            assert!(!k.is_empty())
        }
        assert!(valid_window("00:15-07:25"));
        assert!(!valid_window("24:00-01:00"));
    }
    #[test]
    fn safe_args() {
        assert!(mux("-map 0:a:0 -metadata:s:a:0 language=eng").is_ok());
        assert!(mux("-i http://localhost").is_err());
        assert!(encoding_args("ffmpeg -i {} -c:v libx265 -crf 22 {}").is_ok());
        assert!(encoding_args("-crf 500").is_err());
        assert!(encoding_args("sh file.sh").is_err());
    }
}
