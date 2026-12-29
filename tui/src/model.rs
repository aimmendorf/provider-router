use serde::{de::DeserializeOwned, Deserialize, Deserializer};
pub use serde_json::Value;
use std::collections::HashMap;

pub fn text(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}
pub fn rows(v: &Value) -> &[Value] {
    v.as_array().map_or(&[], Vec::as_slice)
}
fn nullable<'de, D: Deserializer<'de>, T: Deserialize<'de> + Default>(d: D) -> Result<T, D::Error> {
    Ok(Option::deserialize(d)?.unwrap_or_default())
}
// The bridge keys both collections by name; full polls send arrays.
fn keyed<'de, D: Deserializer<'de>, T: DeserializeOwned>(d: D, key: &str) -> Result<Vec<T>, D::Error> {
    let items = match Value::deserialize(d)? {
        Value::Array(a) => a,
        Value::Object(m) => m
            .into_iter()
            .filter_map(|(k, mut v)| {
                v.as_object_mut()?.insert(key.into(), k.into());
                Some(v)
            })
            .collect(),
        _ => vec![],
    };
    Ok(items.into_iter().filter_map(|v| serde_json::from_value(v).ok()).collect())
}
fn pools<'de, D: Deserializer<'de>>(d: D) -> Result<Vec<PaidPool>, D::Error> {
    keyed(d, "pool")
}
fn buckets<'de, D: Deserializer<'de>>(d: D) -> Result<Vec<Bucket>, D::Error> {
    keyed(d, "window")
}

#[derive(Default, Deserialize)]
#[serde(default)]
pub struct Snapshot {
    pub observed_utc: Option<String>,
    #[serde(deserialize_with = "pools")]
    pub paid: Vec<PaidPool>,
    pub gateway: Value,
    pub gateway_deltas: Value,
    pub local: Value,
    pub llama_swap: Value,
    pub teammates: Value,
    pub herdr: Value,
    #[serde(deserialize_with = "nullable")]
    pub pace: HashMap<String, PaceMetric>,
    pub free: Value,
    pub model_performance: Value,
    pub calibration_matrix: Value,
    pub subscription_rollups: Value,
    #[serde(deserialize_with = "nullable")]
    pub daemon: Daemon,
}
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct Daemon {
    pub age_s: Option<f64>,
    pub next_full_s: Option<f64>,
    pub poll_in_flight: Option<bool>,
    pub fast_interval_s: Option<f64>,
    pub slow_interval_s: Option<f64>,
}
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct PaidPool {
    #[serde(deserialize_with = "nullable")]
    pub pool: String,
    pub title: Option<String>,
    pub provider: Option<String>,
    pub source: Option<String>,
    pub plan: Option<String>,
    pub binding: Option<String>,
    pub coupling: Value,
    pub calibrations: Value,
    #[serde(deserialize_with = "buckets")]
    pub buckets: Vec<Bucket>,
}
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct Bucket {
    #[serde(deserialize_with = "nullable")]
    pub window: String,
    pub remaining_pct: Option<f64>,
    pub effective_pct: Option<f64>,
    pub phantom_pct: Option<f64>,
    pub stale: Option<bool>,
    pub reset_utc: Option<String>,
}
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct PaceMetric {
    pub remaining_s: Option<f64>,
    pub window_elapsed_pct: Option<f64>,
    pub pace_status: Option<String>,
    pub quota_used_pct: Option<f64>,
    pub pace_ratio: Option<f64>,
}
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct HistoryResponse {
    #[serde(deserialize_with = "nullable")]
    pub hours: f64,
    pub observed_utc: Option<String>,
    #[serde(deserialize_with = "nullable")]
    pub series: HashMap<String, Vec<HistoryPoint>>,
}
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct HistoryPoint {
    pub ts_utc: Option<String>,
    pub remaining_pct: Option<f64>,
    pub reset_utc: Option<String>,
}
pub enum ConnectionState {
    Live,
    Reconnecting(String),
    CachedOffline,
}

impl Snapshot {
    pub fn gpu(&self) -> &Value {
        if self.llama_swap.is_object() {
            &self.llama_swap
        } else if self.local.is_object() {
            &self.local["llama_swap"]
        } else {
            rows(&self.local).iter().find(|x| x["id"] == "local-llama-swap").unwrap_or(&Value::Null)
        }
    }
    pub fn locked(&self) -> bool {
        self.gpu()["paused"] == true || self.gpu()["status"] == "paused"
    }
    pub fn online(&self) -> bool {
        self.gateway["status"] == "online"
    }
}
impl PaidPool {
    pub fn name(&self) -> &str {
        self.title.as_deref().filter(|s| !s.is_empty()).unwrap_or(&self.pool)
    }
    fn fresh(&self, window: &str) -> Option<&Bucket> {
        self.buckets.iter().find(|b| b.window == window && b.stale != Some(true))
    }
    pub fn hero_bucket(&self) -> Option<&Bucket> {
        ["weekly", "monthly", "5h"].into_iter().find_map(|w| self.fresh(w))
    }
    pub fn burst_5h(&self) -> Option<&Bucket> {
        self.fresh("weekly")?;
        self.fresh("5h")
    }
    pub fn primary(&self) -> Option<&Bucket> {
        self.hero_bucket()
    }
    pub fn eq(&self) -> Option<f64> {
        rows(&self.calibrations).iter().find_map(|v| v["remaining_est"]["usable_now"]["eq"].as_f64())
    }
}
impl Bucket {
    pub fn pct(&self) -> Option<f64> {
        self.effective_pct.or(self.remaining_pct).map(|x| x.clamp(0., 100.))
    }
}

// UTC ISO timestamps from timeutil.iso_utc, reduced to epoch seconds.
pub fn epoch(s: &str) -> Option<i64> {
    let part = |i, j| s.get(i..j)?.parse::<i64>().ok();
    let (y, m, d) = (part(0, 4)?, part(5, 7)?, part(8, 10)?);
    let y = y - i64::from(m <= 2);
    let march = if m <= 2 { m + 9 } else { m - 3 };
    let days = y * 365 + y / 4 - y / 100 + y / 400 + (153 * march + 2) / 5 + d - 719469;
    Some(days * 86400 + part(11, 13)? * 3600 + part(14, 16)? * 60 + part(17, 19)?)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn full() {
        let s:Snapshot=serde_json::from_str(r#"{"paid":[{"pool":"a","buckets":[{"window":"5h","effective_pct":20,"remaining_pct":58}]}],"pace":{"a|5h":{"pace_status":"over"}},"daemon":{"age_s":2},"local":[{"id":"local-llama-swap","status":"paused"}]}"#).unwrap();
        assert!(s.locked());
        assert_eq!(s.paid[0].primary().unwrap().pct(), Some(20.));
        assert_eq!(s.pace["a|5h"].pace_status.as_deref(), Some("over"));
    }
    #[test]
    fn compact() {
        let s:Snapshot=serde_json::from_str(r#"{"paid":{"a":{"title":null,"buckets":{"weekly":{"remaining_pct":88}}}},"local":{"llama_swap":{"paused":true}},"gateway":null,"daemon":null}"#).unwrap();
        assert!(s.locked());
        assert_eq!(s.paid[0].name(), "a");
        assert_eq!(s.paid[0].buckets[0].window, "weekly");
        assert_eq!(epoch("1970-01-01T00:00:00Z"), Some(0));
    }
}
