# Charge media-tool queue wait to the AV1 preview budget

![Measured controlled before/after media-slot waiting test](../images/av1-preview-queue-deadline.svg)

Previously the adaptive preview entered its media-tool semaphore before
starting the asyncio timeout. An optional preview could consequently wait
outside its advertised budget. The deadline now includes source profiling
time and semaphore acquisition, while ordinary and full preview limits
remain 90 and 120 seconds respectively. A busy slot that outlives the
budget returns an inconclusive `preview_deadline` report; it does not
interrupt the current work or launch a delayed encoder.

## Controlled timing test

A real asyncio semaphore was held for 100 ms with a scaled-down 25 ms
preview budget. The source/profile and probe were simulated to isolate
queue waiting and avoid launching any actual encoder.

| Mode | Prior behavior | Updated behavior |
| --- | ---: | ---: |
| Quick preview | 101.206 ms, 1 probe call | 25.686 ms, 0 probe calls |
| Full preview | 100.929 ms, 1 probe call | 25.606 ms, 0 probe calls |

Both updated paths returned the explicit deadline status. This is a
controlled local timing test, not a production Railway latency figure.
Existing memory admission, quality checks and active codec remain
unchanged. Regression tests exercise the locked semaphore for both modes.
