# Changelog

## [0.17.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.16.0...v0.17.0) (2026-12-30)


### Features

* add access token overrides on basin and stream handles (C14) ([#188](https://github.com/s2-streamstore/s2-sdk-python/issues/188)) ([c592115](https://github.com/s2-streamstore/s2-sdk-python/commit/c592115360be32cd83d12ab83ccc764042de07e1))
* add monotonic timing callbacks and stream benchmark ([#191](https://github.com/s2-streamstore/s2-sdk-python/issues/191)) ([c6a63da](https://github.com/s2-streamstore/s2-sdk-python/commit/c6a63da7c8370976dd458c9ee415499a8ee2350c))

## [0.16.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.15.1...v0.16.0) (2026-12-23)


### Features

* add unprocessed error code and update s2-specs ([#178](https://github.com/s2-streamstore/s2-sdk-python/issues/178)) ([6a63d2e](https://github.com/s2-streamstore/s2-sdk-python/commit/6a63d2e80523352e918af9665ea7195a23e8af30))


### Bug Fixes

* enforce 253-byte stream name limit in client validation ([#180](https://github.com/s2-streamstore/s2-sdk-python/issues/180)) ([a2126e7](https://github.com/s2-streamstore/s2-sdk-python/commit/a2126e777ae9ddb3540181a30129329f6542eba7))


### Reverts

* "fix: enforce 253-byte stream name limit in client validation" ([#180](https://github.com/s2-streamstore/s2-sdk-python/issues/180)) ([#185](https://github.com/s2-streamstore/s2-sdk-python/issues/185)) ([c5fd6b2](https://github.com/s2-streamstore/s2-sdk-python/commit/c5fd6b21c193ad52478319c1285afe3bcd48d928))

## [0.15.1](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.15.0...v0.15.1) (2026-12-16)


### Bug Fixes

* **http:** ack buffered flow-control bytes when cancelling during header flush ([#175](https://github.com/s2-streamstore/s2-sdk-python/issues/175)) ([cd5db48](https://github.com/s2-streamstore/s2-sdk-python/commit/cd5db483f1e1f891f42e3281dfa4dc93cf663f7f))

## [0.15.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.14.0...v0.15.0) (2026-12-16)


### ⚠ BREAKING CHANGES

* Conforms to the S2 SDK specification, including API renames and runtime behavior changes that a type checker will not catch (task cancellation, `reconfigure_*` `None` vs `UNSET`, `linger=0`, and command records). Read the [Migration Guide](https://github.com/s2-streamstore/s2-sdk-python/blob/main/MIGRATION.md) before upgrading from v0.14.0.

### Features

* conform to the S2 SDK specification ([4210486](https://github.com/s2-streamstore/s2-sdk-python/commit/42104861ee7706122ea006cb69d98def46e5a546))
* expose private DNS name for AWS PrivateLink on locations ([#160](https://github.com/s2-streamstore/s2-sdk-python/issues/160)) ([046cc83](https://github.com/s2-streamstore/s2-sdk-python/commit/046cc83b26be76100bed5d53c671a0c82bd17b0d))


### Bug Fixes

* keep an input dequeued by a cancelled append session attempt ([#162](https://github.com/s2-streamstore/s2-sdk-python/issues/162)) ([553eb17](https://github.com/s2-streamstore/s2-sdk-python/commit/553eb174f97de4438100358e114be992991ee442))


### Performance Improvements

* **sessions,http:** flatten read/ack pipelines and trim per-batch overhead ([#173](https://github.com/s2-streamstore/s2-sdk-python/issues/173)) ([8fa4f60](https://github.com/s2-streamstore/s2-sdk-python/commit/8fa4f60277a97eb0b92dacf121b0a63bfe5f5316))

## [0.14.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.13.1...v0.14.0) (2026-11-18)


### Features

* expose private networking details on locations ([#158](https://github.com/s2-streamstore/s2-sdk-python/issues/158)) ([79f465d](https://github.com/s2-streamstore/s2-sdk-python/commit/79f465d1cc925a8b09813a4d84bfaa570a7597ef))
* network policies ([#159](https://github.com/s2-streamstore/s2-sdk-python/issues/159)) ([232b216](https://github.com/s2-streamstore/s2-sdk-python/commit/232b216333b2b8555b4f265f89e8d6a18a97c56e))


### Bug Fixes

* classify definite append failures correctly ([#154](https://github.com/s2-streamstore/s2-sdk-python/issues/154)) ([f067cf7](https://github.com/s2-streamstore/s2-sdk-python/commit/f067cf78aae3c7fb6269745771a244ef62d105a6))

## [0.13.1](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.13.0...v0.13.1) (2026-11-16)


### Bug Fixes

* tolerate response values this SDK version does not know ([#151](https://github.com/s2-streamstore/s2-sdk-python/issues/151)) ([4ed0f78](https://github.com/s2-streamstore/s2-sdk-python/commit/4ed0f7891312ebe6be20088d44420cc5b0fcf4fb))

## [0.13.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.12.0...v0.13.0) (2026-10-14)


### Features

* support estimated billable usage metrics ([#149](https://github.com/s2-streamstore/s2-sdk-python/issues/149)) ([677e241](https://github.com/s2-streamstore/s2-sdk-python/commit/677e241790a457f9f48b16b7e9385185443b1441))


### Documentation

* add env-endpoints example snippet ([#147](https://github.com/s2-streamstore/s2-sdk-python/issues/147)) ([745c1de](https://github.com/s2-streamstore/s2-sdk-python/commit/745c1de4384f8709489b766453bde2ec692923c3))

## [0.12.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.11.0...v0.12.0) (2026-09-28)


### ⚠ BREAKING CHANGES

* use string storage classes and expose location offerings ([#139](https://github.com/s2-streamstore/s2-sdk-python/issues/139))

### Features

* use string storage classes and expose location offerings ([#139](https://github.com/s2-streamstore/s2-sdk-python/issues/139)) ([c2ff3f4](https://github.com/s2-streamstore/s2-sdk-python/commit/c2ff3f43b0252220d4a283aaba7dc234faad7a27))


### Bug Fixes

* preserve uncertainty across append retries ([#137](https://github.com/s2-streamstore/s2-sdk-python/issues/137)) ([bf927e9](https://github.com/s2-streamstore/s2-sdk-python/commit/bf927e9f3e799f8448b8a3d5017611a3ef1c3b91))

## [0.11.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.10.0...v0.11.0) (2026-09-17)


### Features

* support stream configuration during on-demand stream creation ([#130](https://github.com/s2-streamstore/s2-sdk-python/issues/130)) ([c0aa081](https://github.com/s2-streamstore/s2-sdk-python/commit/c0aa0815a80552133d6278522f0538b8da1f6bc0))

## [0.10.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.9.0...v0.10.0) (2026-09-13)


### Features

* validate stream names and access token IDs (reject NUL bytes) ([#114](https://github.com/s2-streamstore/s2-sdk-python/issues/114)) ([c18d589](https://github.com/s2-streamstore/s2-sdk-python/commit/c18d5893ced88c9a656c8ad091eee69f21a7eb81))


### Bug Fixes

* automatic batching can exceed `max_bytes` ([#123](https://github.com/s2-streamstore/s2-sdk-python/issues/123)) ([3508dd2](https://github.com/s2-streamstore/s2-sdk-python/commit/3508dd226e570dc658c738cd875cb886be6ea6d0))
* concurrent conn checkouts can continue after pool close ([#131](https://github.com/s2-streamstore/s2-sdk-python/issues/131)) ([25cf0a1](https://github.com/s2-streamstore/s2-sdk-python/commit/25cf0a1198dbc3d31fb1ba0401d7e14d0cf382af))
* conns opened while closing the pool are not closed  ([#121](https://github.com/s2-streamstore/s2-sdk-python/issues/121)) ([6e3cd2f](https://github.com/s2-streamstore/s2-sdk-python/commit/6e3cd2f4d15cfc5bed16659bb289820e583fe22a))
* conns that received `GOAWAY` during checkout are added to the pool ([#122](https://github.com/s2-streamstore/s2-sdk-python/issues/122)) ([ef430fc](https://github.com/s2-streamstore/s2-sdk-python/commit/ef430fc5f541dc7df981f8adedfe0671ad9214a2))
* incorrect tracking of usable conns in reaper ([#132](https://github.com/s2-streamstore/s2-sdk-python/issues/132)) ([e7f63b8](https://github.com/s2-streamstore/s2-sdk-python/commit/e7f63b8ce089bc325a7b660ac41f1aae9a90991b))
* missing input exhaustion check before append session completion ([#125](https://github.com/s2-streamstore/s2-sdk-python/issues/125)) ([298766c](https://github.com/s2-streamstore/s2-sdk-python/commit/298766c379b627796aab0446f422fc45fb18b31d))
* queue sentinels in `finally` can hang append session during task cancellation ([#129](https://github.com/s2-streamstore/s2-sdk-python/issues/129)) ([564851e](https://github.com/s2-streamstore/s2-sdk-python/commit/564851e5a9ef885016360b860d37d76737304698))

## [0.9.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.8.0...v0.9.0) (2026-09-09)


### Features

* act on reconnect advice ([#110](https://github.com/s2-streamstore/s2-sdk-python/issues/110)) ([95ef75f](https://github.com/s2-streamstore/s2-sdk-python/commit/95ef75fe3d873a4c868f3f33664eee4f5829fb93))

## [0.8.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.7.2...v0.8.0) (2026-08-17)


### Features

* add `flush` method to `Producer` ([#103](https://github.com/s2-streamstore/s2-sdk-python/issues/103)) ([4b896b7](https://github.com/s2-streamstore/s2-sdk-python/commit/4b896b7433f1eb51e1e62385b42be73b2cef5153))

## [0.7.2](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.7.1...v0.7.2) (2026-08-15)


### Bug Fixes

* unretrieved exceptions reported during `Future`/`Task` finalization  ([#99](https://github.com/s2-streamstore/s2-sdk-python/issues/99)) ([054b13a](https://github.com/s2-streamstore/s2-sdk-python/commit/054b13ad639b846732703da55a08bdfdb09e49c5))

## [0.7.1](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.7.0...v0.7.1) (2026-08-12)


### Bug Fixes

* transport use-after-close crashes append session  ([#93](https://github.com/s2-streamstore/s2-sdk-python/issues/93)) ([b075858](https://github.com/s2-streamstore/s2-sdk-python/commit/b0758585dbfe926ee48a06126f03ef207889f75a))

## [0.7.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.6.0...v0.7.0) (2026-07-21)


### ⚠ BREAKING CHANGES

* introduce `ReadSession` with caught-up state tracking  ([#88](https://github.com/s2-streamstore/s2-sdk-python/issues/88))

### Features

* introduce `ReadSession` with caught-up state tracking  ([#88](https://github.com/s2-streamstore/s2-sdk-python/issues/88)) ([55da950](https://github.com/s2-streamstore/s2-sdk-python/commit/55da9502bac470b0baf8cbd6780c9e89474ce866))


### Documentation

* use context manager in read session examples ([#90](https://github.com/s2-streamstore/s2-sdk-python/issues/90)) ([6cfbd98](https://github.com/s2-streamstore/s2-sdk-python/commit/6cfbd98558fcba56c5c14cf426eee327004c6f46))

## [0.6.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.5.0...v0.6.0) (2026-07-08)


### ⚠ BREAKING CHANGES

* incorrect and inconsistent yield semantics in `append_record_batches` ([#85](https://github.com/s2-streamstore/s2-sdk-python/issues/85))

### Bug Fixes

* incorrect and inconsistent yield semantics in `append_record_batches` ([#85](https://github.com/s2-streamstore/s2-sdk-python/issues/85)) ([65c5590](https://github.com/s2-streamstore/s2-sdk-python/commit/65c559042332a1c06eaa320be0b03ac03dd7a355))
* uncaught `asyncio.CancelledError` in `Connection.send_headers` ([#87](https://github.com/s2-streamstore/s2-sdk-python/issues/87)) ([c050a9d](https://github.com/s2-streamstore/s2-sdk-python/commit/c050a9d02326293bbf1099c71a12efca956b6f36))

## [0.5.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.4.3...v0.5.0) (2026-07-07)


### Features

* use `a.s2.dev` as the default account endpoint ([#83](https://github.com/s2-streamstore/s2-sdk-python/issues/83)) ([4e060c7](https://github.com/s2-streamstore/s2-sdk-python/commit/4e060c7b8899742967d512bf19e10e5fec6a4b6c))

## [0.4.3](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.4.2...v0.4.3) (2026-06-23)


### Documentation

* update encryption examples for central docs site  ([#79](https://github.com/s2-streamstore/s2-sdk-python/issues/79)) ([973f6b7](https://github.com/s2-streamstore/s2-sdk-python/commit/973f6b7a242475fa4300b7b01cd03c8b4384cdab))

## [0.4.2](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.4.1...v0.4.2) (2026-06-13)


### Bug Fixes

* incorrect ack deadline semantics in append session  ([#64](https://github.com/s2-streamstore/s2-sdk-python/issues/64)) ([248e5c0](https://github.com/s2-streamstore/s2-sdk-python/commit/248e5c0b1a2776edcd59783826feee34842651d8))
* unawaited `asyncio.Task` cancellations  ([#78](https://github.com/s2-streamstore/s2-sdk-python/issues/78)) ([4d4ac80](https://github.com/s2-streamstore/s2-sdk-python/commit/4d4ac8022ec4b773dff506b0f0cbec220906ec67))

## [0.4.1](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.4.0...v0.4.1) (2026-06-09)


### Bug Fixes

* missing `fallible` decorator for public methods in `ops` mod ([#71](https://github.com/s2-streamstore/s2-sdk-python/issues/71)) ([74d7c70](https://github.com/s2-streamstore/s2-sdk-python/commit/74d7c70c7ca3aaaa7f4538dd5e3d9840f55f6e38))
* missing check for unexpected response stream close in append session  ([#74](https://github.com/s2-streamstore/s2-sdk-python/issues/74)) ([1d68ddf](https://github.com/s2-streamstore/s2-sdk-python/commit/1d68ddf22a3eaa4c6b2fbd0826d46b70435a5161))

## [0.4.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.3.1...v0.4.0) (2026-05-23)


### ⚠ BREAKING CHANGES

* add `location` ops, replace `BasinScope` with `LocationInfo` ([#61](https://github.com/s2-streamstore/s2-sdk-python/issues/61))

### Features

* add `location` ops, replace `BasinScope` with `LocationInfo` ([#61](https://github.com/s2-streamstore/s2-sdk-python/issues/61)) ([d1157ad](https://github.com/s2-streamstore/s2-sdk-python/commit/d1157adb1471dbba6abdc1c6a495cfac204d6c4e))

## [0.3.1](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.3.0...v0.3.1) (2026-05-23)


### Documentation

* add missing note block to `ensure_stream` op ([#59](https://github.com/s2-streamstore/s2-sdk-python/issues/59)) ([2ce5fef](https://github.com/s2-streamstore/s2-sdk-python/commit/2ce5fefb5d1aece49d2a46dbf945391387b412cd))

## [0.3.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.2.2...v0.3.0) (2026-05-21)


### Features

* add `ensure_basin` and `ensure_stream` ops   ([#56](https://github.com/s2-streamstore/s2-sdk-python/issues/56)) ([b57079c](https://github.com/s2-streamstore/s2-sdk-python/commit/b57079c7aab1d104320491526b635a94cb6cd00e))

## [0.2.2](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.2.1...v0.2.2) (2026-05-17)


### Bug Fixes

* uncapped and eager backoff calculation  ([#52](https://github.com/s2-streamstore/s2-sdk-python/issues/52)) ([89ba250](https://github.com/s2-streamstore/s2-sdk-python/commit/89ba250d48c2d388bc3c9ec7063dcc8c12afe515))

## [0.2.1](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.2.0...v0.2.1) (2026-05-11)


### Bug Fixes

* batch accumulator doesn't flush when source iter raises  ([#49](https://github.com/s2-streamstore/s2-sdk-python/issues/49)) ([cd20814](https://github.com/s2-streamstore/s2-sdk-python/commit/cd208149b2d69a2e075a44f6a894ffc469d57014))
* incorrect frame signal reset condition after resending append inputs  ([#47](https://github.com/s2-streamstore/s2-sdk-python/issues/47)) ([49c3237](https://github.com/s2-streamstore/s2-sdk-python/commit/49c3237a7c37cc5b63f0327688aab53ac468412d))
* pending streams not failed when GOAWAY is received  ([#50](https://github.com/s2-streamstore/s2-sdk-python/issues/50)) ([74baa61](https://github.com/s2-streamstore/s2-sdk-python/commit/74baa612bf102d12b850301fc678d4df6f1c670d))

## [0.2.0](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.1.3...v0.2.0) (2026-04-23)


### Features

* encryption support ([#37](https://github.com/s2-streamstore/s2-sdk-python/issues/37)) ([2106eda](https://github.com/s2-streamstore/s2-sdk-python/commit/2106eda2f4ba531584f6e66f1b703aa4d519a7b7))

## [0.1.3](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.1.2...v0.1.3) (2026-04-14)


### Bug Fixes

* incorrect tracking of limits after client-side filtering ([#34](https://github.com/s2-streamstore/s2-sdk-python/issues/34)) ([d69e4f0](https://github.com/s2-streamstore/s2-sdk-python/commit/d69e4f0f7e7dc8ec997bd675b96944577bc3036c))

## [0.1.2](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.1.1...v0.1.2) (2026-04-11)


### Bug Fixes

* `CommandRecord.trim` raises `OverflowError` instead of `S2ClientError` ([#29](https://github.com/s2-streamstore/s2-sdk-python/issues/29)) ([f394b1e](https://github.com/s2-streamstore/s2-sdk-python/commit/f394b1ec769d395493256cb89adbb97d2485e077))
* ack for an already cancelled ticket future crashes append session ([#27](https://github.com/s2-streamstore/s2-sdk-python/issues/27)) ([496acfe](https://github.com/s2-streamstore/s2-sdk-python/commit/496acfe4d8f9132f83651614e553627bf0e0ca27))
* linger timeout closes async iterator in `append_record_batches` ([#28](https://github.com/s2-streamstore/s2-sdk-python/issues/28)) ([aaf4bfe](https://github.com/s2-streamstore/s2-sdk-python/commit/aaf4bfe08bd517ee8b429cdc805f1479e08d1343))
* malformed terminal message raises `AttributeError` instead of `S2ServerError` ([#30](https://github.com/s2-streamstore/s2-sdk-python/issues/30)) ([fe08739](https://github.com/s2-streamstore/s2-sdk-python/commit/fe0873989fb3c57dfa036523b9eadbe3a15e8362))
* received data not fully acknowledged during h2 stream cleanup ([#31](https://github.com/s2-streamstore/s2-sdk-python/issues/31)) ([f3527d6](https://github.com/s2-streamstore/s2-sdk-python/commit/f3527d6356e212adb26fd72d248b695c0efede7d))


### Documentation

* add examples for centralized SDK docs  ([#12](https://github.com/s2-streamstore/s2-sdk-python/issues/12)) ([9895ffb](https://github.com/s2-streamstore/s2-sdk-python/commit/9895ffb8da830c297ce1037b3a3743854cee6a59))

## [0.1.1](https://github.com/s2-streamstore/s2-sdk-python/compare/v0.1.0...v0.1.1) (2026-04-08)


### Bug Fixes

* `producer.close()` orphans drain task on error   ([#17](https://github.com/s2-streamstore/s2-sdk-python/issues/17)) ([e448d1d](https://github.com/s2-streamstore/s2-sdk-python/commit/e448d1d8885cd70581746db753d9a9344692d66b))
* body gen hangs on retry when inputs exhausted in append session ([#13](https://github.com/s2-streamstore/s2-sdk-python/issues/13)) ([043be93](https://github.com/s2-streamstore/s2-sdk-python/commit/043be930772f007919d94ebb63c2544acad4c370))
* linger resets on each record arrival in `append_record_batches` ([#14](https://github.com/s2-streamstore/s2-sdk-python/issues/14)) ([70ce203](https://github.com/s2-streamstore/s2-sdk-python/commit/70ce203556ff334a75cb788b3ca53d4dc2839de7))

## 0.1.0 (2026-04-07)


### Features

* add initial version of `s2-sdk` ([#1](https://github.com/s2-streamstore/s2-sdk-python/issues/1)) ([3dc9795](https://github.com/s2-streamstore/s2-sdk-python/commit/3dc979596b10db0881dd3132165467a227ad79d3))
