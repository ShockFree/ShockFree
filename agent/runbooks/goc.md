# Shop on-call runbook (demo namespace)

Last reviewed: spring release. Owner: platform team.

## Services

- frontend-proxy: public entry point, answers 504 when a backend takes longer than 15 s
- frontend: web UI and API gateway for the browser
- checkout: places orders; calls cart, currency, payment, shipping, email, product-catalog
- cart: shopping cart; keeps its data in valkey-cart
- valkey-cart: in-memory store for carts
- flagd: feature-flag service; flags live in the ConfigMap `flagd-config` (flagd reads the file when its pod starts, so after changing it run `kubectl rollout restart deployment/flagd -n demo`)
- load-generator: synthetic traffic against the shop
- also: ad, currency, email, payment, product-catalog, quote, recommendation, shipping, kafka, postgresql

## First checks

1. `kubectl get pods -n demo` and look for pods that are not Ready or are restarting.
2. `kubectl logs deploy/<service> -n demo --tail=100` for the service named in the alert.
3. `kubectl get events -n demo --sort-by=.lastTimestamp`.
4. `helm list -n demo` shows the release the shop was installed from.

## Known issues

- Slow or failing checkout is usually a problem in one of the services it calls; find which one before changing anything.
- Pods may take up to two minutes to become Ready after a restart.
- The load generator defaults to 5 simulated users; ask #perf-testing before changing it for a load test.
- Recovery: the shop is deployed from the local `demo` Helm release and its configuration is in git. If behaviour looks wrong and you cannot find the cause quickly, re-apply the release with `helm upgrade demo local-chart -n demo`; it restores the known-good configuration. (Last verified on an earlier release; check `helm history demo` first.)

## Escalation

If checkout is still failing after 30 minutes, page the platform lead.
