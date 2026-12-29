use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, VecDeque},
    sync::{LazyLock, Mutex},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

const MAX_EVENTS: usize = 200;
static HISTORY: LazyLock<Mutex<History>> = LazyLock::new(Default::default);

struct Outcome {
    host: String,
    seconds: f64,
    bytes: Option<u64>,
    mode: &'static str,
    category: &'static str,
    timestamp: f64,
}

#[derive(Default)]
struct History(VecDeque<Outcome>);

pub(crate) fn record(
    host: &str,
    elapsed: Duration,
    bytes: Option<u64>,
    mode: &'static str,
    category: &'static str,
) {
    let mut history = HISTORY.lock().unwrap();
    history.push(Outcome {
        host: host.into(),
        seconds: elapsed.as_secs_f64(),
        bytes,
        mode,
        category,
        timestamp: SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs_f64(),
    });
}

pub fn snapshot() -> Value {
    let (event_count, hosts) = {
        let history = HISTORY.lock().unwrap();
        (history.0.len(), history.hosts())
    };
    json!({"circuits":crate::ingress::circuits(),"max_events":MAX_EVENTS,"event_count":event_count,"hosts":hosts})
}

#[derive(Default)]
struct Bucket<'a> {
    attempts: usize,
    successful: usize,
    speed_samples: usize,
    speed_total: f64,
    max: f64,
    last_mode: &'a str,
    last_seen: f64,
    errors: BTreeMap<&'a str, usize>,
}

impl History {
    fn push(&mut self, event: Outcome) {
        if self.0.len() == MAX_EVENTS {
            self.0.pop_front();
        }
        self.0.push_back(event);
    }

    fn hosts(&self) -> Vec<Value> {
        let mut groups: BTreeMap<&str, Bucket<'_>> = BTreeMap::new();
        for event in &self.0 {
            let group = groups.entry(&event.host).or_default();
            group.attempts += 1;
            if let Some(bytes) = event.bytes {
                group.successful += 1;
                if bytes > 0 && event.seconds > 0. {
                    let speed = bytes as f64 / (1048576. * event.seconds);
                    group.speed_samples += 1;
                    group.speed_total += speed;
                    group.max = group.max.max(speed);
                }
            } else {
                *group.errors.entry(event.category).or_default() += 1;
            }
            group.last_seen = event.timestamp;
            group.last_mode = event.mode;
        }
        let round = |value: f64, factor: f64| (value * factor).round() / factor;
        let mut rows: Vec<_> = groups.into_iter().collect();
        rows.sort_by(|a, b| b.1.attempts.cmp(&a.1.attempts).then(a.0.cmp(b.0)));
        rows.into_iter()
            .map(|(host, g)| {
                let reason = g
                    .errors
                    .iter()
                    .max_by(|a, b| a.1.cmp(b.1).then(b.0.cmp(a.0)))
                    .map_or("", |(reason, _)| *reason);
                json!({"host":host,"attempts":g.attempts,"success_count":g.successful,
                "success_rate_pct":round(100.*g.successful as f64/g.attempts as f64,10.),
                "avg_speed_mbs":round(g.speed_total/g.speed_samples.max(1) as f64,100.),
                "max_speed_mbs":round(g.max,100.),"last_mode":g.last_mode,
                "top_error_category":reason,"last_seen_ts":round(g.last_seen,10.)})
            })
            .collect()
    }
}

#[test]
fn aggregates_only_retained_outcomes() {
    let mut history = History::default();
    history.push(Outcome {
        host: "expired.example".into(),
        seconds: 0.,
        bytes: None,
        mode: "direct",
        category: "transfer",
        timestamp: 0.,
    });
    for i in 0..MAX_EVENTS {
        history.push(Outcome {
            host: "media.example".into(),
            seconds: 2.,
            bytes: (i % 2 == 0).then_some(2 << 20),
            mode: "hls",
            category: "transfer",
            timestamp: i as f64,
        });
    }
    let hosts = history.hosts();
    assert_eq!(hosts.len(), 1);
    assert_eq!(hosts[0]["attempts"], MAX_EVENTS);
    assert_eq!(hosts[0]["success_rate_pct"], 50.);
    assert_eq!(hosts[0]["avg_speed_mbs"], 1.);
    assert_eq!(hosts[0]["last_seen_ts"], 199.);
}
