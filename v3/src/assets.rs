pub fn asset(path: &str) -> Option<&'static [u8]> {
    match path {
        "/app.css" => Some(include_bytes!("../../bot/web/app.css")),
        "/app.js" => Some(include_bytes!("../../bot/web/app.js")),
        "/icon-192.png" => Some(include_bytes!("../../bot/web/icon-192.png")),
        "/icon-512.png" => Some(include_bytes!("../../bot/web/icon-512.png")),
        "/icon.svg" => Some(include_bytes!("../../bot/web/icon.svg")),
        "/index.html" => Some(include_bytes!("../../bot/web/index.html")),
        "/js/api.js" => Some(include_bytes!("../../bot/web/js/api.js")),
        "/js/charts.js" => Some(include_bytes!("../../bot/web/js/charts.js")),
        "/js/router.js" => Some(include_bytes!("../../bot/web/js/router.js")),
        "/js/store.js" => Some(include_bytes!("../../bot/web/js/store.js")),
        "/js/ui.js" => Some(include_bytes!("../../bot/web/js/ui.js")),
        "/js/views/cockpit.js" => Some(include_bytes!("../../bot/web/js/views/cockpit.js")),
        "/js/views/history.js" => Some(include_bytes!("../../bot/web/js/views/history.js")),
        "/js/views/history_media.js" => {
            Some(include_bytes!("../../bot/web/js/views/history_media.js"))
        }
        "/js/views/ops.js" => Some(include_bytes!("../../bot/web/js/views/ops.js")),
        "/js/views/overview.js" => Some(include_bytes!("../../bot/web/js/views/overview.js")),
        "/js/views/queue.js" => Some(include_bytes!("../../bot/web/js/views/queue.js")),
        "/js/views/queue_controls.js" => {
            Some(include_bytes!("../../bot/web/js/views/queue_controls.js"))
        }
        "/js/views/queue_job.js" => Some(include_bytes!("../../bot/web/js/views/queue_job.js")),
        "/js/views/rss.js" => Some(include_bytes!("../../bot/web/js/views/rss.js")),
        "/js/views/settings.js" => Some(include_bytes!("../../bot/web/js/views/settings.js")),
        "/js/views/studio.js" => Some(include_bytes!("../../bot/web/js/views/studio.js")),
        "/js/views/studio_compare.js" => {
            Some(include_bytes!("../../bot/web/js/views/studio_compare.js"))
        }
        "/js/views/workflows.js" => Some(include_bytes!("../../bot/web/js/views/workflows.js")),
        "/login.css" => Some(include_bytes!("../../bot/web/login.css")),
        "/login.html" => Some(include_bytes!("../../bot/web/login.html")),
        "/login.js" => Some(include_bytes!("../../bot/web/login.js")),
        "/manifest.webmanifest" => Some(include_bytes!("../../bot/web/manifest.webmanifest")),
        "/sw.js" => Some(include_bytes!("../../bot/web/sw.js")),
        _ => None,
    }
}
