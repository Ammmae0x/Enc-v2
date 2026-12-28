// Test-only RPC boundary. All invocation bodies terminate here. Keep grammers'
// own sender handle, retry policy and TL request/response serialization.
impl SenderPoolRunner {
    pub async fn run_fixture<F>(mut self, mut reply: F)
    where
        F: FnMut(i32, &[u8]) -> Result<Vec<u8>, InvocationError> + Send,
    {
        let mut pending = tokio::task::JoinSet::new();
        while let Some(request) = self.request_rx.recv().await {
            match request {
                Request::Invoke { dc_id, body, tx } => {
                    while pending.try_join_next().is_some() {}
                    assert!(pending.len() < 8);
                    let response = reply(dc_id, &body);
                    pending.spawn(async move {
                        tokio::time::sleep(Duration::from_millis(10)).await;
                        let _ = tx.send(response);
                    });
                }
                other => {
                    if self.process_request(other).await.is_break() {
                        break;
                    }
                }
            }
        }
        pending.shutdown().await;
    }
}
