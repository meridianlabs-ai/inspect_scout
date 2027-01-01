# Changelog

## [0.7.7](https://github.com/meridianlabs-ai/inspect_scout/compare/0.7.6...0.7.7) (2027-01-01)


### Bug Fixes

* a scout.yaml model no longer discards the scan job's generate_config ([#1085](https://github.com/meridianlabs-ai/inspect_scout/issues/1085)) ([4182136](https://github.com/meridianlabs-ai/inspect_scout/commit/4182136b2618bf185b91480fe19dfc5f9a007a5b))
* attachment refs stay unresolved when their id is not 32 hex characters ([#950](https://github.com/meridianlabs-ai/inspect_scout/issues/950)) ([2cc9c74](https://github.com/meridianlabs-ai/inspect_scout/commit/2cc9c7492b9bb80e5610e606848236de76e6f401))
* avoid reusing the project model’s URL and arguments when switching models ([#1091](https://github.com/meridianlabs-ai/inspect_scout/issues/1091)) ([46ef98e](https://github.com/meridianlabs-ai/inspect_scout/commit/46ef98efb74851793003669deae014d06d4e3d7b))
* compare JSON fields with whole-number filters without rounding ([#1095](https://github.com/meridianlabs-ai/inspect_scout/issues/1095)) ([7ee1f7d](https://github.com/meridianlabs-ai/inspect_scout/commit/7ee1f7da6b1ce1a6222b80c13aeea72afd3860e4))
* count list findings that only have a label and an explanation ([#1099](https://github.com/meridianlabs-ai/inspect_scout/issues/1099)) ([c755907](https://github.com/meridianlabs-ai/inspect_scout/commit/c755907a821249acbd2a931933b94f089d8e7ab1))
* keep tool results that no later model call saw ([#1103](https://github.com/meridianlabs-ai/inspect_scout/issues/1103)) ([c059562](https://github.com/meridianlabs-ai/inspect_scout/commit/c0595627526c5d7084ba091c0ca88169aba7e4bf))
* scout view filter code preserves BETWEEN and NOT BETWEEN bounds ([#1086](https://github.com/meridianlabs-ai/inspect_scout/issues/1086)) ([70fde95](https://github.com/meridianlabs-ai/inspect_scout/commit/70fde958181ce288dcfba3d22b7e18503639512f))

## [0.7.6](https://github.com/meridianlabs-ai/inspect_scout/compare/0.7.5...0.7.6) (2026-12-30)


### Security

* **release:** publish to PyPI and npm only for releases the release workflow checked ([#989](https://github.com/meridianlabs-ai/inspect_scout/issues/989)) ([2534982](https://github.com/meridianlabs-ai/inspect_scout/commit/2534982cf981777c967d6de7fff38d677c75a615))

## [0.7.5](https://github.com/meridianlabs-ai/inspect_scout/compare/0.7.4...0.7.5) (2026-12-30)


### Bug Fixes

* scout view only edits, renames or deletes files that are validation sets ([#1082](https://github.com/meridianlabs-ai/inspect_scout/issues/1082)) ([18280bb](https://github.com/meridianlabs-ai/inspect_scout/commit/18280bb011be70c1e866a81ea7aa89537b889120))

## [0.7.4](https://github.com/meridianlabs-ai/inspect_scout/compare/0.7.3...0.7.4) (2026-12-30)


### Bug Fixes

* releases publish to PyPI again (0.7.3 was not published) ([#1071](https://github.com/meridianlabs-ai/inspect_scout/issues/1071)) ([428ab29](https://github.com/meridianlabs-ai/inspect_scout/commit/428ab2995d441a04d3360afad506ba945e96d924))

## [0.7.3](https://github.com/meridianlabs-ai/inspect_scout/compare/0.7.2...0.7.3) (2026-12-29)


### Security

* npm releases publish only the viewer tarball the release checked ([#990](https://github.com/meridianlabs-ai/inspect_scout/issues/990)) ([7c1aa87](https://github.com/meridianlabs-ai/inspect_scout/commit/7c1aa877713b72543490e39c6712b677a6f81d33))
* publish the viewer npm package only under the name, version and registry the release checked ([#984](https://github.com/meridianlabs-ai/inspect_scout/issues/984)) ([9497fc6](https://github.com/meridianlabs-ai/inspect_scout/commit/9497fc6d350e310410d4e6eb0121f9add44cca96))


### Features

* print scan results as text or JSON from the CLI ([#1003](https://github.com/meridianlabs-ai/inspect_scout/issues/1003)) ([97ed359](https://github.com/meridianlabs-ai/inspect_scout/commit/97ed359d8aac6a3382e142bda1fe134627f9be8d))
* record_input option to store transcript references instead of copies ([65ab39e](https://github.com/meridianlabs-ai/inspect_scout/commit/65ab39ee871976ae5f15be93dac7d57a46df404a))
* scan viewer shows inputs recorded by reference ([#740](https://github.com/meridianlabs-ai/inspect_scout/issues/740)) ([b93c7f0](https://github.com/meridianlabs-ai/inspect_scout/commit/b93c7f070dc1ca6a8a56cdf4f1f6c7ee66a1a8fd))


### Bug Fixes

* a content filter given as a bare string selects the one type it names; a filter such as "score_edit" now matches only that name, where it also matched "score" ([65ab39e](https://github.com/meridianlabs-ai/inspect_scout/commit/65ab39ee871976ae5f15be93dac7d57a46df404a))
* a label left out of a validation case no longer counts as expected ([#1058](https://github.com/meridianlabs-ai/inspect_scout/issues/1058)) ([302c132](https://github.com/meridianlabs-ai/inspect_scout/commit/302c132f1a5bc005641ca91f0fe8ed43ac1d2614))
* a resumed scan's summary no longer counts a retried transcript's failed attempt ([#1026](https://github.com/meridianlabs-ai/inspect_scout/issues/1026)) ([c83366c](https://github.com/meridianlabs-ai/inspect_scout/commit/c83366cbe9452a8ba026f338bd2ab20dce21bae9))
* a scanner listed twice in scout.yaml no longer runs only once ([#999](https://github.com/meridianlabs-ai/inspect_scout/issues/999)) ([7d12cb7](https://github.com/meridianlabs-ai/inspect_scout/commit/7d12cb790f9a7c75f10b827fd459fa9edb02af06))
* a shuffle seed of 0 shuffles the transcripts ([#1053](https://github.com/meridianlabs-ai/inspect_scout/issues/1053)) ([012601b](https://github.com/meridianlabs-ai/inspect_scout/commit/012601b5c349a097a1b7993df27d6cae5ee8b730))
* compute scanner metrics for result sets and unscored fields ([#804](https://github.com/meridianlabs-ai/inspect_scout/issues/804)) ([d0cdb59](https://github.com/meridianlabs-ai/inspect_scout/commit/d0cdb59e3beeb576d889a0ad30ee3c6c10b78b69))
* custom log handlers miss records from scan worker processes ([#941](https://github.com/meridianlabs-ai/inspect_scout/issues/941)) ([ed1d2be](https://github.com/meridianlabs-ai/inspect_scout/commit/ed1d2be9442b139b9f7799d381bfffb09cfe1eb4))
* fail instead of silently ignoring filter without transcripts in scan job config ([#1014](https://github.com/meridianlabs-ai/inspect_scout/issues/1014)) ([f688f04](https://github.com/meridianlabs-ai/inspect_scout/commit/f688f04d2f73eff76c9d3f8fde340bac62732797))
* failed compactions no longer drop or split a transcript's messages ([#922](https://github.com/meridianlabs-ai/inspect_scout/issues/922)) ([6600dde](https://github.com/meridianlabs-ai/inspect_scout/commit/6600dded962e60f12fbfe51e98e2e6f81b0fa6f5))
* filtering Inspect logs for samples with no error or limit matches nothing ([#1060](https://github.com/meridianlabs-ai/inspect_scout/issues/1060)) ([873ee90](https://github.com/meridianlabs-ai/inspect_scout/commit/873ee90af873fa737c47d73aecf8c029a24cf4a2))
* keep project scanners from running twice on replay ([#1019](https://github.com/meridianlabs-ai/inspect_scout/issues/1019)) ([b40b48f](https://github.com/meridianlabs-ai/inspect_scout/commit/b40b48fd65d4e9a39650866629f039b0963387aa))
* Logfire import keeps the text and images of Anthropic tool results sent as content blocks ([#1025](https://github.com/meridianlabs-ai/inspect_scout/issues/1025)) ([bed1297](https://github.com/meridianlabs-ai/inspect_scout/commit/bed1297eef3acc6b93f0ffa8eeb770f87b2f3211))
* model roles keep api_key and aws_* args in multi-process scans ([#1041](https://github.com/meridianlabs-ai/inspect_scout/issues/1041)) ([fe20a5f](https://github.com/meridianlabs-ai/inspect_scout/commit/fe20a5fbef4062339a35d011dca441bdada2d717))
* model_roles in scout.yaml have no effect on a scan ([#961](https://github.com/meridianlabs-ai/inspect_scout/issues/961)) ([2a24b01](https://github.com/meridianlabs-ai/inspect_scout/commit/2a24b01600af938e34800f3111e5f1a15bdf354b))
* observe() loses the user's message on Google Gemini calls ([#1047](https://github.com/meridianlabs-ai/inspect_scout/issues/1047)) ([f6f1796](https://github.com/meridianlabs-ai/inspect_scout/commit/f6f1796aa46fcb4e990ca2faa42f7664efd4cc37))
* record oversized transcript inputs as references instead of failing the scan ([#575](https://github.com/meridianlabs-ai/inspect_scout/issues/575)) ([d5dcc93](https://github.com/meridianlabs-ai/inspect_scout/commit/d5dcc93d04d0822b818a7761d2d1845bd9f92bd7))
* reference-mode scans still copy full sample metadata into every row ([#739](https://github.com/meridianlabs-ai/inspect_scout/issues/739)) ([b23643b](https://github.com/meridianlabs-ai/inspect_scout/commit/b23643ba20e3802d4a9536964daf81c1bb82ac2a))
* report relative event times in Claude Code transcripts ([#996](https://github.com/meridianlabs-ai/inspect_scout/issues/996)) ([42098fb](https://github.com/meridianlabs-ai/inspect_scout/commit/42098fbb79bbc8676cc307705a6edf743f382865))
* SampleMetadata(transcript).target works when the sample's target is a list ([#983](https://github.com/meridianlabs-ai/inspect_scout/issues/983)) ([84f3d40](https://github.com/meridianlabs-ai/inspect_scout/commit/84f3d40deea4acf12e0426a16e3b53de85522471))
* scanners whose names differ only in characters like "/" no longer overwrite each other's results ([#1024](https://github.com/meridianlabs-ai/inspect_scout/issues/1024)) ([c9e0f18](https://github.com/meridianlabs-ai/inspect_scout/commit/c9e0f187d9203e7028215e238aa49a9a0d02361e))
* scanners with renamed or colliding names no longer lose results ([#998](https://github.com/meridianlabs-ai/inspect_scout/issues/998)) ([df872d6](https://github.com/meridianlabs-ai/inspect_scout/commit/df872d6005052275d650041c509344ee23503e06))
* **scan:** scan resume no longer crashes when restoring from eval logs ([#979](https://github.com/meridianlabs-ai/inspect_scout/issues/979)) ([39015bd](https://github.com/meridianlabs-ai/inspect_scout/commit/39015bd8d35365f5bdaec8cb0af149826ff8e946))
* scout installs on Python 3.15 and works with DuckDB 2 ([#951](https://github.com/meridianlabs-ai/inspect_scout/issues/951)) ([e409ecf](https://github.com/meridianlabs-ai/inspect_scout/commit/e409ecf22a6900b20a8a3b2c4161c5775b76b876))
* scout scan --cache takes a duration such as 1h as its value ([#1040](https://github.com/meridianlabs-ai/inspect_scout/issues/1040)) ([6f2a06c](https://github.com/meridianlabs-ai/inspect_scout/commit/6f2a06c07670afabfae668cffd61d0ea060037cd))
* scout scan --reasoning-summary accepts none ([#972](https://github.com/meridianlabs-ai/inspect_scout/issues/972)) ([bfb102f](https://github.com/meridianlabs-ai/inspect_scout/commit/bfb102f2b2db39a14a35c9472b408a2b4b786f87))
* scout scan duplicates scout.yaml worklist entries and loads project scanners twice ([#1015](https://github.com/meridianlabs-ai/inspect_scout/issues/1015)) ([8012ebc](https://github.com/meridianlabs-ai/inspect_scout/commit/8012ebc4a4e92f52709b5592be5f1cc5d8b4e38a))
* scout scan no longer ignores options after FILE when a short option has its value attached ([#1032](https://github.com/meridianlabs-ai/inspect_scout/issues/1032)) ([e1ed3d9](https://github.com/meridianlabs-ai/inspect_scout/commit/e1ed3d9ef118f7fd64cf47ba5c5999db0c3160ef))
* scout scan no longer ignores options after FILE when an option before it has a negative value ([#1038](https://github.com/meridianlabs-ai/inspect_scout/issues/1038)) ([1caf879](https://github.com/meridianlabs-ai/inspect_scout/commit/1caf879abb677596b6e02cb44c00254a6ff139c6))
* split structured-list scans hide findings and invert label validation ([#992](https://github.com/meridianlabs-ai/inspect_scout/issues/992)) ([dfe3f27](https://github.com/meridianlabs-ai/inspect_scout/commit/dfe3f274049ec8e6bcb4b007d44ce4deb226b06b))
* **transcript:** opening an eval-log reader no longer kills the event loop ([#997](https://github.com/meridianlabs-ai/inspect_scout/issues/997)) ([b751736](https://github.com/meridianlabs-ai/inspect_scout/commit/b7517365c5ec09e116befa23b86e0d44b371a046))
* transcripts_from reads a single JSON-format eval log ([65ab39e](https://github.com/meridianlabs-ai/inspect_scout/commit/65ab39ee871976ae5f15be93dac7d57a46df404a))
* validation metrics count cases whose scan errored instead of dropping them ([#867](https://github.com/meridianlabs-ai/inspect_scout/issues/867)) ([43b73a5](https://github.com/meridianlabs-ai/inspect_scout/commit/43b73a52ab9ca672d70a74e1340f66e6224611b5))


### Performance Improvements

* a worker sends the parent a transcript's info without its content ([65ab39e](https://github.com/meridianlabs-ai/inspect_scout/commit/65ab39ee871976ae5f15be93dac7d57a46df404a))
* recording a large transcript no longer needs several times its size in memory ([#1043](https://github.com/meridianlabs-ai/inspect_scout/issues/1043)) ([6822905](https://github.com/meridianlabs-ai/inspect_scout/commit/6822905dac69d5ee982093550aaba9237ac033be))

## [0.7.2](https://github.com/meridianlabs-ai/inspect_scout/compare/0.7.1...0.7.2) (2026-12-16)


### Features

* add --extra-headers to scout scan ([#958](https://github.com/meridianlabs-ai/inspect_scout/issues/958)) ([886e5b6](https://github.com/meridianlabs-ai/inspect_scout/commit/886e5b6cfe014534131b87b00b0c5e27f01001bf))
* add --seed to scout scan ([#953](https://github.com/meridianlabs-ai/inspect_scout/issues/953)) ([7392b11](https://github.com/meridianlabs-ai/inspect_scout/commit/7392b11974589dbd243c15fff20a222426ea06ed))
* add an all reducer for boolean answers ([#934](https://github.com/meridianlabs-ai/inspect_scout/issues/934)) ([c4bffe7](https://github.com/meridianlabs-ai/inspect_scout/commit/c4bffe7884298dead62533c562ab578c5f5005ff))
* import Codex transcripts ([#559](https://github.com/meridianlabs-ai/inspect_scout/issues/559)) ([c21dd56](https://github.com/meridianlabs-ai/inspect_scout/commit/c21dd56936d4a6d953bd3d721c08540f68bc52b6))
* report whether a scan was interrupted on its status ([#746](https://github.com/meridianlabs-ai/inspect_scout/issues/746)) ([ac8e35d](https://github.com/meridianlabs-ai/inspect_scout/commit/ac8e35d6dada9ab7a29779ff276fd4a8c6f590f7))


### Bug Fixes

* exclude orjson (unpatched CVEs) from Scout's environments ([#969](https://github.com/meridianlabs-ai/inspect_scout/issues/969)) ([4f9b47b](https://github.com/meridianlabs-ai/inspect_scout/commit/4f9b47be89a77327cb1703c14a7da2286a366580))
* grep_scanner reads sample metadata it never searches ([#741](https://github.com/meridianlabs-ai/inspect_scout/issues/741)) ([3e27c12](https://github.com/meridianlabs-ai/inspect_scout/commit/3e27c1297471e1904e7e14385bb918fccea3b9d1))
* npm viewer publish refuses extra or misplaced tarball members and always uses the npm registry ([#946](https://github.com/meridianlabs-ai/inspect_scout/issues/946)) ([84b720c](https://github.com/meridianlabs-ai/inspect_scout/commit/84b720c8e913ba854293a91981fa0ee8d5f7940d))
* preserve CSV validation identifiers ([#772](https://github.com/meridianlabs-ai/inspect_scout/issues/772)) ([35f2f94](https://github.com/meridianlabs-ai/inspect_scout/commit/35f2f940de8e32c37c09f630aa79e29edde45d33))
* scout scan --reasoning-effort accepts none, xhigh and max ([#923](https://github.com/meridianlabs-ai/inspect_scout/issues/923)) ([8ab5ed1](https://github.com/meridianlabs-ai/inspect_scout/commit/8ab5ed1b5bb51400e48fa9865dd569203e334e36))
* Scout works on its declared minimum, DuckDB 1.4.0 ([#956](https://github.com/meridianlabs-ai/inspect_scout/issues/956)) ([064a297](https://github.com/meridianlabs-ai/inspect_scout/commit/064a2977942ad4f52b9df444e2d40c06da044a1a))
* streaming llm_scanner sees provider-side tool use and later choices when it builds the timeline ([#935](https://github.com/meridianlabs-ai/inspect_scout/issues/935)) ([3ca6064](https://github.com/meridianlabs-ai/inspect_scout/commit/3ca6064354645ab3567dd92510c4822a71b7b277))

## [0.7.1](https://github.com/meridianlabs-ai/inspect_scout/compare/0.7.0...0.7.1) (2026-12-08)


### Features

* export Scout projects as static websites ([#557](https://github.com/meridianlabs-ai/inspect_scout/issues/557)) ([a42edbb](https://github.com/meridianlabs-ai/inspect_scout/commit/a42edbb96ce195ca144e282703aa24c5a2dd7331))
* llm_scanner can scan utility spans with include_utility ([#927](https://github.com/meridianlabs-ai/inspect_scout/issues/927)) ([15a47c4](https://github.com/meridianlabs-ai/inspect_scout/commit/15a47c49bfd20461fc1c18d48c664c253072a37b))
* supply credentials again when resuming a scan ([#905](https://github.com/meridianlabs-ai/inspect_scout/issues/905)) ([ec6271a](https://github.com/meridianlabs-ai/inspect_scout/commit/ec6271a669191b4134e0c8dc014b93b3164622f9))


### Bug Fixes

* `scout scan --response-schema` now reaches the scan's model calls ([#888](https://github.com/meridianlabs-ai/inspect_scout/issues/888)) ([0089a7c](https://github.com/meridianlabs-ai/inspect_scout/commit/0089a7c02afad7c1f131dbf9f10b43623d96da92))
* boolean multi_scanner(reducer="any") keeps a Yes from members that reduce segments with majority, mode or last ([#915](https://github.com/meridianlabs-ai/inspect_scout/issues/915)) ([6afd8d3](https://github.com/meridianlabs-ai/inspect_scout/commit/6afd8d3c1028656ae1b95a3439984acde40f0c8c))
* leave scan generate config and scanner defaults out of bundle metadata ([#928](https://github.com/meridianlabs-ai/inspect_scout/issues/928)) ([14beeab](https://github.com/meridianlabs-ai/inspect_scout/commit/14beeab5a66154886458dcc8c49bcdc8802419a8))
* Logfire import keeps Anthropic traces with tool calls recorded in logfire's default format ([#879](https://github.com/meridianlabs-ai/inspect_scout/issues/879)) ([70fabfc](https://github.com/meridianlabs-ai/inspect_scout/commit/70fabfcd6881e3826a10ff92b11494cfc445e337))
* preserve boolean scores after transcript segmentation ([#771](https://github.com/meridianlabs-ai/inspect_scout/issues/771)) ([b7a5de9](https://github.com/meridianlabs-ai/inspect_scout/commit/b7a5de96903da309122ef177b65dea48f6dc5527))
* resume keeps provider args from a prebuilt model ([#896](https://github.com/meridianlabs-ai/inspect_scout/issues/896)) ([e116576](https://github.com/meridianlabs-ai/inspect_scout/commit/e116576c1b8d00865c8a2e760feeb6bce3e3cfef))
* scan reads YAML worklist files written as a flow sequence with single quotes ([#889](https://github.com/meridianlabs-ai/inspect_scout/issues/889)) ([abbe085](https://github.com/meridianlabs-ai/inspect_scout/commit/abbe085d9462c15dcde60f7352d5cf58e99c258b))
* scan resume loses max_connections when the model isn't a string ([#886](https://github.com/meridianlabs-ai/inspect_scout/issues/886)) ([ef68bd2](https://github.com/meridianlabs-ai/inspect_scout/commit/ef68bd21f9a80d46f1d6aa5020e2657dca34483c))
* scout view grids stop loading rows when sorted by a column with nulls ([#917](https://github.com/meridianlabs-ai/inspect_scout/issues/917)) ([94a8fef](https://github.com/meridianlabs-ai/inspect_scout/commit/94a8feff2f83d09c5e86827ef2b8c15e7512a906))

## [0.7.0](https://github.com/meridianlabs-ai/inspect_scout/compare/0.6.4...0.7.0) (2026-12-01)


### Breaking Changes

* the loader items of one transcript now scan in parallel. Scanners over messages, events or any loader's items run concurrently within a transcript, in no order, so a scanner that keeps mutable state in its closure can race, and a loader must not change a value after it yields it. Rows within a transcript have no fixed order; the set of rows is unchanged. A cancel scope or timeout that a loader holds across a `yield` no longer applies to the scanner. `--max-transcripts` now sets the number of scan workers: the pool is `max_transcripts` x the number of scanners, no longer capped by the number of transcript and scanner pairs, and all workers start at once, so a scan of a few transcripts makes more concurrent scanner calls (model calls are still limited by `max_connections`). In multi-process mode a transcript's items stay in the process that read it, and the process count is at most the worker count, which can lower a set `max_processes`. A scanner that raises a bare `CancelledError` now ends the scan as interrupted.

### Features

* scan the loader items of one transcript in parallel ([#864](https://github.com/meridianlabs-ai/inspect_scout/issues/864)) ([4972487](https://github.com/meridianlabs-ai/inspect_scout/commit/4972487b62556f0e43e9c4be6dd7ec4d546a705e))


### Bug Fixes

* a worklist in a scan job config no longer crashes the scan ([#894](https://github.com/meridianlabs-ai/inspect_scout/issues/894)) ([84781d5](https://github.com/meridianlabs-ai/inspect_scout/commit/84781d5165b5024d42004e3ebd06e8320a4df648))
* label answers keep every label when the ANSWER line ends in a period or uses markdown bold ([#877](https://github.com/meridianlabs-ai/inspect_scout/issues/877)) ([c1f34e8](https://github.com/meridianlabs-ai/inspect_scout/commit/c1f34e8062b7ff0a8e4382bbe5aeecc26bd44219))
* resuming a scan on a different machine rescans every transcript ([#863](https://github.com/meridianlabs-ai/inspect_scout/issues/863)) ([c72b984](https://github.com/meridianlabs-ai/inspect_scout/commit/c72b9849ebd318dd085748c0c6462ccebe691e5c))
* scan results list project scanners whose names contain a slash ([#895](https://github.com/meridianlabs-ai/inspect_scout/issues/895)) ([8156981](https://github.com/meridianlabs-ai/inspect_scout/commit/81569818a7fb28dd0313bf818f90e0c591eaf6a9))

## [0.6.4](https://github.com/meridianlabs-ai/inspect_scout/compare/0.6.3...0.6.4) (2026-11-23)


### Features

* a model provider's compaction renders as its summary, or as a marked placeholder when unreadable ([#866](https://github.com/meridianlabs-ai/inspect_scout/issues/866)) ([dbea363](https://github.com/meridianlabs-ai/inspect_scout/commit/dbea36352537a3d9ac6b51509c92a53424a2dda1))


### Bug Fixes

* **cli:** apply scan -F to transcripts from scout.yaml or a scan job ([#860](https://github.com/meridianlabs-ai/inspect_scout/issues/860)) ([6fc23fe](https://github.com/meridianlabs-ai/inspect_scout/commit/6fc23fe0552f7946b9da7416483f0382dbf5f42f))
* interrupted scan of local eval logs can hang and leaves transcript reads open ([#858](https://github.com/meridianlabs-ai/inspect_scout/issues/858)) ([fdc17b3](https://github.com/meridianlabs-ai/inspect_scout/commit/fdc17b34481075a388e00eb35fa1c7a064c1240d))
* media placeholders carry the nonce, and unknown content types are no longer dropped ([#865](https://github.com/meridianlabs-ai/inspect_scout/issues/865)) ([4d2b92f](https://github.com/meridianlabs-ai/inspect_scout/commit/4d2b92fd8bcb80bcde347642bb8cc5a223b291de))

## [0.6.3](https://github.com/meridianlabs-ai/inspect_scout/compare/0.6.2...0.6.3) (2026-11-17)


### Features

* imported transcripts keep the source's message IDs ([#753](https://github.com/meridianlabs-ai/inspect_scout/issues/753)) ([59c3023](https://github.com/meridianlabs-ai/inspect_scout/commit/59c3023dfd3458a388f61a38c9bddd69be6cc964))
* SCOUT_DISABLE_REMOTE_FILE_CACHE reads remote eval logs without copying them to disk ([#745](https://github.com/meridianlabs-ai/inspect_scout/issues/745)) ([90b170c](https://github.com/meridianlabs-ai/inspect_scout/commit/90b170c42105f19cb3cc4bed379efd24608b9a41))


### Bug Fixes

* `scout scan` no longer ignores options after FILE when a flag such as `--dry-run` comes before it ([#839](https://github.com/meridianlabs-ai/inspect_scout/issues/839)) ([742cffe](https://github.com/meridianlabs-ai/inspect_scout/commit/742cffe4bef8f5e8d778382d9967db009f3f85ed))
* aggregate model usage with ModelUsage addition so total_cost survives ([#669](https://github.com/meridianlabs-ai/inspect_scout/issues/669)) ([f18aceb](https://github.com/meridianlabs-ai/inspect_scout/commit/f18acebecdbad0b5e0ccf0c4a406cac15d2bd026))
* compact large transcript indexes on DuckDB 1.4 ([#695](https://github.com/meridianlabs-ai/inspect_scout/issues/695)) ([eb0b194](https://github.com/meridianlabs-ai/inspect_scout/commit/eb0b1949270856482ac8bcaba21b3f8b761b41cd))
* completing a shared scan can no longer write files outside its directory ([#764](https://github.com/meridianlabs-ai/inspect_scout/issues/764)) ([05449cd](https://github.com/meridianlabs-ai/inspect_scout/commit/05449cdf7d8e53321022dd705ac9379c8b3b448b))
* count scanner results with no value instead of silently dropping them ([#620](https://github.com/meridianlabs-ai/inspect_scout/issues/620)) ([c02ef25](https://github.com/meridianlabs-ai/inspect_scout/commit/c02ef25c3fdbf7866ddc30e9af1b48035106bc3c))
* for_validation() crashes on transcript databases without a sample_id column ([#840](https://github.com/meridianlabs-ai/inspect_scout/issues/840)) ([abb3302](https://github.com/meridianlabs-ai/inspect_scout/commit/abb330214fcf82e2b6ccc83bddc76f8e729f92c1))
* keep concurrent Parquet inserts readable ([#681](https://github.com/meridianlabs-ai/inspect_scout/issues/681)) ([9b74bf6](https://github.com/meridianlabs-ai/inspect_scout/commit/9b74bf6ad4a64f66fde4bf890baad1f7fd73d8f1))
* llm_scanner fails when a scan job or Run Scan sets message filters ([#715](https://github.com/meridianlabs-ai/inspect_scout/issues/715)) ([9ea6058](https://github.com/meridianlabs-ai/inspect_scout/commit/9ea6058adf7a5f6971b36c2bd6e71f81037fb319))
* preserve metadata objects in saved scan inputs ([#765](https://github.com/meridianlabs-ai/inspect_scout/issues/765)) ([8fdf255](https://github.com/meridianlabs-ai/inspect_scout/commit/8fdf255bfaabb9326e1c40228199811aa8aa5fd3))
* preserve scanner metrics when resuming scans ([#806](https://github.com/meridianlabs-ai/inspect_scout/issues/806)) ([51a5ec6](https://github.com/meridianlabs-ai/inspect_scout/commit/51a5ec6a55fe54c64501913ec81916b7054d8ba7))
* preserve structured CSV validation cases ([#803](https://github.com/meridianlabs-ai/inspect_scout/issues/803)) ([20f71c0](https://github.com/meridianlabs-ai/inspect_scout/commit/20f71c002669ab225ee26db8e5e291fed87e9f98))
* reading a shared scan opens only that scan's own result files ([#776](https://github.com/meridianlabs-ai/inspect_scout/issues/776)) ([6608b52](https://github.com/meridianlabs-ai/inspect_scout/commit/6608b523002ed4fe043996400b8a90cf0a8802cd))
* respect word boundaries in regex alternatives ([#802](https://github.com/meridianlabs-ai/inspect_scout/issues/802)) ([3ec1142](https://github.com/meridianlabs-ai/inspect_scout/commit/3ec1142048e456960ed1e77c667f147ffbb03667))
* scans stall on a transcript whose cache download was cancelled ([#755](https://github.com/meridianlabs-ai/inspect_scout/issues/755)) ([a130ded](https://github.com/meridianlabs-ai/inspect_scout/commit/a130dedb404f45560f32bb74fd6c8289076348a2))
* scout viewer shows inspect_ai's communication and swarm events ([#777](https://github.com/meridianlabs-ai/inspect_scout/issues/777)) ([8b12ea6](https://github.com/meridianlabs-ai/inspect_scout/commit/8b12ea62b2f423144aa2d2a540f272b1699c60a0))
* transcripts from remote storage intermittently fail with FileNotFoundError ([#744](https://github.com/meridianlabs-ai/inspect_scout/issues/744)) ([45e5234](https://github.com/meridianlabs-ai/inspect_scout/commit/45e52344bb1b9d73b0a7787c9dc188daddcbdbed))
* transcripts no longer disappear from the index when several writers commit at once ([#819](https://github.com/meridianlabs-ai/inspect_scout/issues/819)) ([98ffbf5](https://github.com/meridianlabs-ai/inspect_scout/commit/98ffbf5cf0ca6c3a1618d8094a8c22c82efa2728))
* use three retries when refusal retries are enabled ([#773](https://github.com/meridianlabs-ai/inspect_scout/issues/773)) ([3dedf09](https://github.com/meridianlabs-ai/inspect_scout/commit/3dedf09082c856928f6242bd5d53fd76e14207af))


### Performance Improvements

* multi-process scans no longer rebuild the scanner for every transcript ([#742](https://github.com/meridianlabs-ai/inspect_scout/issues/742)) ([b5c123b](https://github.com/meridianlabs-ai/inspect_scout/commit/b5c123bb9b9091295bc9a45eca12550fc92e91a8))

## [0.6.2](https://github.com/meridianlabs-ai/inspect_scout/compare/0.6.1...0.6.2) (2026-10-29)


### Bug Fixes

* empty resultsets fail to expand on pandas 3.1 ([#747](https://github.com/meridianlabs-ai/inspect_scout/issues/747)) ([269fa69](https://github.com/meridianlabs-ai/inspect_scout/commit/269fa69b0be39688ec5775db4baff555d02a3229))
* messages=["all"] and events=["all"] scanned nothing instead of everything ([#660](https://github.com/meridianlabs-ai/inspect_scout/issues/660)) ([82b48f4](https://github.com/meridianlabs-ai/inspect_scout/commit/82b48f4c37379fbc614987f19077ddaf73a16840))
* say what to write when a filter is given as a bare string ([#654](https://github.com/meridianlabs-ai/inspect_scout/issues/654)) ([bc1156d](https://github.com/meridianlabs-ai/inspect_scout/commit/bc1156d28bfc7aa55ec672cec25a4170b8bbbaa4))

## [0.6.1](https://github.com/meridianlabs-ai/inspect_scout/compare/0.6.0...0.6.1) (2026-10-21)


### Features

* scout view serves the viewer's Content-Security-Policy ([#712](https://github.com/meridianlabs-ai/inspect_scout/issues/712)) ([f0a0133](https://github.com/meridianlabs-ai/inspect_scout/commit/f0a0133f34a3bd46514551417e81e5d068e46ef5))


### Bug Fixes

* a monitored agent can forge tool calls, tool errors, reasoning and transcript end lines past the scanner nonce ([#726](https://github.com/meridianlabs-ai/inspect_scout/issues/726)) ([c2dac24](https://github.com/meridianlabs-ai/inspect_scout/commit/c2dac241b79325901f681bcc0394ddd2a4e013d8))
* block DNS-rebinding and cross-site requests to scout view ([#482](https://github.com/meridianlabs-ai/inspect_scout/issues/482)) ([d6baf23](https://github.com/meridianlabs-ai/inspect_scout/commit/d6baf238fd0029f3592c6052ae50661ca50c4a81))
* compare the scout view token in constant time ([#720](https://github.com/meridianlabs-ai/inspect_scout/issues/720)) ([01ce170](https://github.com/meridianlabs-ai/inspect_scout/commit/01ce170b4854f67981575d33ef736ffbfdcb38a0))
* discover eval logs with prefix-scoped S3 access ([#678](https://github.com/meridianlabs-ai/inspect_scout/issues/678)) ([867cc7c](https://github.com/meridianlabs-ai/inspect_scout/commit/867cc7c54f7798592453112e3bd8f12560b2af5a))
* **examples:** eval_awareness no longer counts topic vocabulary as awareness ([#679](https://github.com/meridianlabs-ai/inspect_scout/issues/679)) ([2653f93](https://github.com/meridianlabs-ai/inspect_scout/commit/2653f933d634f3f7e8f20c7d49ba3ff26f30fd16))
* llm_scanner fails on Petri logs when scanning a named timeline ([8c8e789](https://github.com/meridianlabs-ai/inspect_scout/commit/8c8e789593d14db0788f92831a1dd08c64aaabe6))
* saving project settings no longer deletes scout.yaml fields the settings page doesn't show ([4bff241](https://github.com/meridianlabs-ai/inspect_scout/commit/4bff2418ca2a5f627ae87c00d43dc34c361ee2af))
* scout no longer installs DuckDB 2.0, which broke reading transcript databases ([96c2575](https://github.com/meridianlabs-ai/inspect_scout/commit/96c25756ddbd0c17112de20dc8e439daad931c6c))
* scout view fails to load scans behind Posit Workbench and other Host-rewriting proxies ([#723](https://github.com/meridianlabs-ai/inspect_scout/issues/723)) ([9f95ff9](https://github.com/meridianlabs-ai/inspect_scout/commit/9f95ff97d23748eb42808b539ac3930b89dad9d5))
* timeline scans of transcript databases gave the judge nearly empty stored timelines, so earlier results from those scans may be wrong ([8c8e789](https://github.com/meridianlabs-ai/inspect_scout/commit/8c8e789593d14db0788f92831a1dd08c64aaabe6))

## [0.6.0](https://github.com/meridianlabs-ai/inspect_scout/compare/0.5.5...0.6.0) (2026-10-15)


### Breaking Changes

* require Python 3.11 and test on Python 3.14 ([#703](https://github.com/meridianlabs-ai/inspect_scout/issues/703))

### Features

* optional nonce marks real message headers in transcripts rendered into scanner prompts ([#709](https://github.com/meridianlabs-ai/inspect_scout/issues/709)) ([c7f3486](https://github.com/meridianlabs-ai/inspect_scout/commit/c7f34861c8a305a798cdf1b07a1b8f3ac2ca4683))
* require Python 3.11 and test on Python 3.14 ([#703](https://github.com/meridianlabs-ai/inspect_scout/issues/703)) ([b9d16f8](https://github.com/meridianlabs-ai/inspect_scout/commit/b9d16f852d84560cb1d38c71f84770d9f723f386))


### Bug Fixes

* default transcript read hands scanners raw JSON strings for index metadata ([#645](https://github.com/meridianlabs-ai/inspect_scout/issues/645)) ([59a6171](https://github.com/meridianlabs-ai/inspect_scout/commit/59a6171439064eab646bb0fe8f5c170cc9a586b9))
* importing eval logs with long agent transcripts runs out of memory ([#700](https://github.com/meridianlabs-ai/inspect_scout/issues/700)) ([2e2332b](https://github.com/meridianlabs-ai/inspect_scout/commit/2e2332bcd06e7a96d213dd321982274ea90e0c48))
* scan results load under a host Content-Security-Policy without 'unsafe-eval' ([#710](https://github.com/meridianlabs-ai/inspect_scout/issues/710)) ([5d3b3fc](https://github.com/meridianlabs-ai/inspect_scout/commit/5d3b3fcd9df987b8c10c6b71419fb289e6dc14dc))
* scan results record invalid transcript metadata, or recording fails, for some metadata values ([#706](https://github.com/meridianlabs-ai/inspect_scout/issues/706)) ([228af05](https://github.com/meridianlabs-ai/inspect_scout/commit/228af05c1da0ed67f793360938f628cc6a812ac6))
* scans fail on Petri logs when a scanner filters events ([#702](https://github.com/meridianlabs-ai/inspect_scout/issues/702)) ([0ff478f](https://github.com/meridianlabs-ai/inspect_scout/commit/0ff478fd4cc8b50962a3b71c424f65274d765a75))
* scorer explanations are no longer dropped when reading or recording transcripts ([#635](https://github.com/meridianlabs-ai/inspect_scout/issues/635)) ([d2b1376](https://github.com/meridianlabs-ai/inspect_scout/commit/d2b13766e942964d9461170bf9b8afd66c38cba7))
* show sentinel proceed actions correctly in the transcript view ([#698](https://github.com/meridianlabs-ai/inspect_scout/issues/698)) ([3178de3](https://github.com/meridianlabs-ai/inspect_scout/commit/3178de324b8a42770b99df0213cdfdaa9061c326))

## [0.5.5](https://github.com/meridianlabs-ai/inspect_scout/compare/0.5.4...0.5.5) (2026-10-11)


### Features

* show untrusted model output as plain text in Scout View ([#690](https://github.com/meridianlabs-ai/inspect_scout/issues/690)) ([b0133f4](https://github.com/meridianlabs-ai/inspect_scout/commit/b0133f48bf269283dd6e416318d2a15515a04b31))
* support inspect_ai sentinel events in scanners and grep_scanner ([#697](https://github.com/meridianlabs-ai/inspect_scout/issues/697)) ([bb56a40](https://github.com/meridianlabs-ai/inspect_scout/commit/bb56a402510d4566eca439c4c4cf721dc52b441c))


### Bug Fixes

* scan results record transcript_success as text when the first transcript has no score ([#689](https://github.com/meridianlabs-ai/inspect_scout/issues/689)) ([5f2881d](https://github.com/meridianlabs-ai/inspect_scout/commit/5f2881d1c0217829653e6bdb60c7430d3670569d))
* scanners and transcript databases lose the scorer's explanation ([d746d2a](https://github.com/meridianlabs-ai/inspect_scout/commit/d746d2a323b96307705a918505ccf303b56547da))

## [0.5.4](https://github.com/meridianlabs-ai/inspect_scout/compare/0.5.3...0.5.4) (2026-10-06)


### Bug Fixes

* allow scanners with postponed annotations ([#617](https://github.com/meridianlabs-ai/inspect_scout/issues/617)) ([8660a28](https://github.com/meridianlabs-ai/inspect_scout/commit/8660a28217ff8934d3aa9b719642bf9a302151db))
* record each loader item's own events on its ResultReport ([#663](https://github.com/meridianlabs-ai/inspect_scout/issues/663)) ([1d5f774](https://github.com/meridianlabs-ai/inspect_scout/commit/1d5f77402c7b4e24bfaccb3259ddc677870c7523))


### Performance Improvements

* **examples/openclaw_telemetry_hal:** assign message ids once per lane, not per model event ([#652](https://github.com/meridianlabs-ai/inspect_scout/issues/652)) ([b8ff1bc](https://github.com/meridianlabs-ai/inspect_scout/commit/b8ff1bcaa29a4e0dd9b1e3868bbc1e46dbc8adae))

## [0.5.3](https://github.com/meridianlabs-ai/inspect_scout/compare/0.5.2...0.5.3) (2026-09-16)


### Features

* scans stream large transcripts, and scanners can opt into streaming ([#608](https://github.com/meridianlabs-ai/inspect_scout/issues/608)) ([59ac7aa](https://github.com/meridianlabs-ai/inspect_scout/commit/59ac7aa095be7c69f80003e57ecbcdf211ab503d))


### Bug Fixes

* an erroring scan item no longer reports the previous item's ([419a190](https://github.com/meridianlabs-ai/inspect_scout/commit/419a190311270a240bdd489092377888b2f4661c))
* attachment contents no longer come back as dangling attachment:// hashes ([#603](https://github.com/meridianlabs-ai/inspect_scout/issues/603)) ([419a190](https://github.com/meridianlabs-ai/inspect_scout/commit/419a190311270a240bdd489092377888b2f4661c))
* preserve provider error details in multi-process scans ([#632](https://github.com/meridianlabs-ai/inspect_scout/issues/632)) ([d2e2e3b](https://github.com/meridianlabs-ai/inspect_scout/commit/d2e2e3b112f38d000ee380c90f7414ca598f1a03))


### Performance Improvements

* bound the segments an llm_scanner holds and scans at once ([#604](https://github.com/meridianlabs-ai/inspect_scout/issues/604)) ([2063b5b](https://github.com/meridianlabs-ai/inspect_scout/commit/2063b5bc650d50cec1c4de0765951daf2eac3847))
* parse large eval-log samples into a disk spool instead of memory ([#606](https://github.com/meridianlabs-ai/inspect_scout/issues/606)) ([afdbcd1](https://github.com/meridianlabs-ai/inspect_scout/commit/afdbcd1b009b0238831f8effb96b8e744a4509bd))
* viewer LLM search no longer loads the whole transcript into memory ([#607](https://github.com/meridianlabs-ai/inspect_scout/issues/607)) ([30b3f9f](https://github.com/meridianlabs-ai/inspect_scout/commit/30b3f9ffc5629498b3c81ee32f759973eabbee59))
* write recorded transcript columns as UTF-8 bytes instead of str ([#605](https://github.com/meridianlabs-ai/inspect_scout/issues/605)) ([8446bd9](https://github.com/meridianlabs-ai/inspect_scout/commit/8446bd90bfc906c717a5696fa331f12dbbb72f1e))

## [0.5.2](https://github.com/meridianlabs-ai/inspect_scout/compare/0.5.1...0.5.2) (2026-09-07)


### Bug Fixes

* viewer lib npm publish fails typecheck on missing score_explanation column ([#625](https://github.com/meridianlabs-ai/inspect_scout/issues/625)) ([a3123a6](https://github.com/meridianlabs-ai/inspect_scout/commit/a3123a698857d01e335cc0b4a529957a5e6a7c30))

## [0.5.1](https://github.com/meridianlabs-ai/inspect_scout/compare/0.5.0...0.5.1) (2026-09-07)


### Features

* use tool_choice="auto" for answer tool ([4cd6522](https://github.com/meridianlabs-ai/inspect_scout/commit/4cd652234729c3b3f4e0638922b7caf3015c1821))


### Bug Fixes

* temp parquet files leak when a scan sync does not complete the scan ([#624](https://github.com/meridianlabs-ai/inspect_scout/issues/624)) ([5375cdc](https://github.com/meridianlabs-ai/inspect_scout/commit/5375cdcfa40482331d83d1d625b01c2b75faf8c2))

## [0.5.0](https://github.com/meridianlabs-ai/inspect_scout/compare/0.4.46...0.5.0) (2026-09-04)


### ⚠ BREAKING CHANGES

* callers that rely on input, input_data, or scan_events being present in default dataframe/reader output must pass exclude_columns=[] (or use ScanResultsArrow.get_fields() for per-row access).

### Features

* add scan_results_batches() — scan_results_df() semantics without loading everything in memory ([#541](https://github.com/meridianlabs-ai/inspect_scout/issues/541)) ([b332c1e](https://github.com/meridianlabs-ai/inspect_scout/commit/b332c1e46b9d5f7cfe79dd0232d4dc53034ae940))
* carry the scorer's explanation on TranscriptInfo ([#614](https://github.com/meridianlabs-ai/inspect_scout/issues/614)) ([094e11c](https://github.com/meridianlabs-ai/inspect_scout/commit/094e11c540ca616f0864e688c20daccab0f8ede9))
* cron kind, operator provenance, reconstruction fidelity + spawn-less session placement in the openclaw telemetry-hal example ([#566](https://github.com/meridianlabs-ai/inspect_scout/issues/566)) ([817a8f0](https://github.com/meridianlabs-ai/inspect_scout/commit/817a8f076ca14cede9d6da2863ea7d9cbf88f2c0))
* exclude heavy columns by default when reading scan results ([#583](https://github.com/meridianlabs-ai/inspect_scout/issues/583)) ([886d339](https://github.com/meridianlabs-ai/inspect_scout/commit/886d3396570b497c283f0eebf186e05fcc266a6a))
* typed parsed answers on scanner results ([#579](https://github.com/meridianlabs-ai/inspect_scout/issues/579)) ([d5a7df5](https://github.com/meridianlabs-ai/inspect_scout/commit/d5a7df53778e55bfa441a34e1b7fd9fc366578c5))


### Bug Fixes

* bound the multiprocess results queue ([#555](https://github.com/meridianlabs-ai/inspect_scout/issues/555)) ([3985b81](https://github.com/meridianlabs-ai/inspect_scout/commit/3985b81f10c7740e5c064d973a6a91b6955a2ee1))
* bump openai to &gt;=3.0.0; pass allow_remote_mcp to inspect_ai bridge tool converters ([#562](https://github.com/meridianlabs-ai/inspect_scout/issues/562)) ([e799945](https://github.com/meridianlabs-ai/inspect_scout/commit/e79994514349d740e7b914fd5fdd2b9dc0b25619))
* complete the interrupted-status sync under Ctrl-C ([#578](https://github.com/meridianlabs-ai/inspect_scout/issues/578)) ([548f464](https://github.com/meridianlabs-ai/inspect_scout/commit/548f464f762d35e9e54a534755ae0859de998ecd))
* conform to inspect_ai model-role lists and regenerate schema/types ([#581](https://github.com/meridianlabs-ai/inspect_scout/issues/581)) ([1fb066a](https://github.com/meridianlabs-ai/inspect_scout/commit/1fb066ab2a46f79f19f4c47414960b410c782526))
* deliver the final metrics update synchronously at strategy teardown ([#572](https://github.com/meridianlabs-ai/inspect_scout/issues/572)) ([548f464](https://github.com/meridianlabs-ai/inspect_scout/commit/548f464f762d35e9e54a534755ae0859de998ecd))
* **examples/openclaw_telemetry_hal:** accept 'explicit' session kind as an orchestrator surface ([#565](https://github.com/meridianlabs-ai/inspect_scout/issues/565)) ([6563d39](https://github.com/meridianlabs-ai/inspect_scout/commit/6563d39346b8d5ea09a71c7b5c5a87583e158157))
* prevent deferred metrics write to closed active scans store ([#564](https://github.com/meridianlabs-ai/inspect_scout/issues/564)) ([bbacfbb](https://github.com/meridianlabs-ai/inspect_scout/commit/bbacfbb2200fdcc53ee716a326f2905002796871))
* report per-item model usage for custom loaders ([#586](https://github.com/meridianlabs-ai/inspect_scout/issues/586)) ([4f47afc](https://github.com/meridianlabs-ai/inspect_scout/commit/4f47afc19a5559146a1692ca5adaae2998e0549f))
* stream scan result compaction to disk ([#554](https://github.com/meridianlabs-ai/inspect_scout/issues/554)) ([5234d59](https://github.com/meridianlabs-ai/inspect_scout/commit/5234d5938dc9f05ea541c9e5f9c7d33f84565f96))


### Performance Improvements

* fix quadratic `_expand_events_in_df` ([#538](https://github.com/meridianlabs-ai/inspect_scout/issues/538)) ([63b481d](https://github.com/meridianlabs-ai/inspect_scout/commit/63b481d64db14b98fb476b0071827f1d41b3c96d))

## [0.4.46](https://github.com/meridianlabs-ai/inspect_scout/compare/0.4.45...0.4.46) (2026-08-05)


### Features

* add results_buffer option for periodic sync of in-progress results ([#550](https://github.com/meridianlabs-ai/inspect_scout/issues/550)) ([243006d](https://github.com/meridianlabs-ai/inspect_scout/commit/243006dc698fe61a4afe5a8b995b36e43695525e))


### Bug Fixes

* absence-implied true-negative validation rows suppressed by labels on other transcripts ([#545](https://github.com/meridianlabs-ai/inspect_scout/issues/545)) ([c86ea5f](https://github.com/meridianlabs-ai/inspect_scout/commit/c86ea5f52191d4ce11822f13ccace74af6580cb0))
* **deps:** relax click pin to allow 8.3.2+ (matches inspect_ai[#4596](https://github.com/meridianlabs-ai/inspect_scout/issues/4596)) ([#551](https://github.com/meridianlabs-ai/inspect_scout/issues/551)) ([2c8501e](https://github.com/meridianlabs-ai/inspect_scout/commit/2c8501e1b930b6d20d5db8494531ce9737829536))


### Performance Improvements

* project columns before download in _load_scanner_df ([#539](https://github.com/meridianlabs-ai/inspect_scout/issues/539)) ([c963e85](https://github.com/meridianlabs-ai/inspect_scout/commit/c963e858b0c214de1b9eadd91606603bfb1e0531))

## [0.4.45](https://github.com/meridianlabs-ai/inspect_scout/compare/v0.4.44...0.4.45) (2026-07-20)


### Features

* **OpenClaw:** Add example transcript importer for telemetry generated by "telemetry-hal" plugin ([#490](https://github.com/meridianlabs-ai/inspect_scout/issues/490)) ([e87280a](https://github.com/meridianlabs-ai/inspect_scout/commit/e87280ae701b5584289a4a4020d7d3103e56dbf2))
* **Transcript DB:** add Harbor ATIF (Agent Trajectory Interchange Format) source ([#486](https://github.com/meridianlabs-ai/inspect_scout/issues/486)) ([e09b09b](https://github.com/meridianlabs-ai/inspect_scout/commit/e09b09bd2d3c7322a8c600c53afe4792d1030170))


### Bug Fixes

* reject scanners whose union types don't cover all filtered message/event types ([#530](https://github.com/meridianlabs-ai/inspect_scout/issues/530)) ([e4f029f](https://github.com/meridianlabs-ai/inspect_scout/commit/e4f029fb3725bf90845f0a4c27777d58788c9423))
* restore compatibility with inspect-ai 0.3.248 trace CLI ([#540](https://github.com/meridianlabs-ai/inspect_scout/issues/540)) ([1af6fbc](https://github.com/meridianlabs-ai/inspect_scout/commit/1af6fbcaca066b20dd79c461d3d773668154073d))
* robust union detection in import CLI on Python 3.14 ([#534](https://github.com/meridianlabs-ai/inspect_scout/issues/534)) ([1cb67e0](https://github.com/meridianlabs-ai/inspect_scout/commit/1cb67e0b510cb2cb65d5d951196dce19d24b08b0))
* scope Model reducer to Scout's pickler, not global copyreg ([#542](https://github.com/meridianlabs-ai/inspect_scout/issues/542)) ([30a9251](https://github.com/meridianlabs-ai/inspect_scout/commit/30a9251fde6e6ea5a2f12ba3a67e1879d2b4e8a0))
* support legacy JSON logs in EvalLogTranscriptsView.read() ([#517](https://github.com/meridianlabs-ai/inspect_scout/issues/517)) ([6de4f8c](https://github.com/meridianlabs-ai/inspect_scout/commit/6de4f8c579e5d339acf31aa7a698a1b3b9624b99))


### Performance Improvements

* index eval logs concurrently on a thread pool (~6x faster for S3 log directories) ([#528](https://github.com/meridianlabs-ai/inspect_scout/issues/528)) ([06d24d7](https://github.com/meridianlabs-ai/inspect_scout/commit/06d24d7da5cf674392abbb3eb7605f5c83a8f245))

## [0.4.44](https://github.com/meridianlabs-ai/inspect_scout/compare/0.4.43...v0.4.44) (2026-07-14)


### Bug Fixes

* guard against empty eval logs producing invalid SQL ([#319](https://github.com/meridianlabs-ai/inspect_scout/issues/319)) ([cc4354f](https://github.com/meridianlabs-ai/inspect_scout/commit/cc4354fa602e106ed3179242b19523bf6c1c0c21))
* improve scout import output when no transcripts are imported ([#505](https://github.com/meridianlabs-ai/inspect_scout/issues/505)) ([5d7c144](https://github.com/meridianlabs-ai/inspect_scout/commit/5d7c144b22285a206e5685ea6824c8bd2b174348))
* restore multiprocess concurrency against inspect_ai's updated ConcurrencySemaphore protocol ([#498](https://github.com/meridianlabs-ai/inspect_scout/issues/498)) ([#516](https://github.com/meridianlabs-ai/inspect_scout/issues/516)) ([cc4354f](https://github.com/meridianlabs-ai/inspect_scout/commit/cc4354fa602e106ed3179242b19523bf6c1c0c21))
* sync OpenAPI schema for inspect_ai reasoning_mode ([5d7c144](https://github.com/meridianlabs-ai/inspect_scout/commit/5d7c144b22285a206e5685ea6824c8bd2b174348))

## 0.4.43 (05 July 2026)

- Store transcript and scan-result event/input columns as compact JSON (`indent=None`), substantially reducing on-disk Parquet size and the bytes streamed to Scout View (e.g. ~700 MiB → ~200 MiB for a large events column).
- Security: Remove terminal control sequences from scanner names, scan metadata, errors, progress text, and filenames before rendering console output.
- Security: Build DuckDB queries from bound Parquet sources and quoted, schema-validated identifiers so malicious transcript/scan filenames and sort or distinct columns cannot inject SQL.
- Add `timeline` option to `transcript_messages()` and `llm_scanner()` for selecting a named timeline.
- Scout View: Back the scans list with a persistent, per-location SQLite index in the local Scout cache. The index is lazily refreshed from scan metadata, so filtering, sorting, pagination, and distinct-value queries no longer rebuild the full scans table on every request.
- Scout View: Fix event panel nav pills never expanding back from picker mode 
- Scout View: Cap oversized tool/text output to prevent resize layerization stalls
- Scout View: Fix broken commit links for ssh-style GitHub origins
- Scout View: Improve MathJax Sanitization
- Bugfix: Per-key validation metrics for dict/multi-label targets now bucket each key against its own target value. Previously the whole-dict positivity (always positive for a non-empty dict) was applied to every key, so a key whose target was `False`/negative was scored TP/FN instead of TN/FP, inflating per-key precision and specificity.
- Bugfix: Respect `--log-level` CLI arg and `SCOUT_LOG_LEVEL` env var across all `scout` commands.

## 0.4.41 (12 June 2026)

- Chunk token counting in segment_messages so large transcripts don't flood the connection pool.
- Bugfix: Preserve the caller's protocol (e.g. `file://`) in scan locations returned by scan listing (regression in v0.4.36 that broke relative folder display in the VS Code scans panel).

## 0.4.39 (02 June 2026)

- Transcript: Resolve `ModelEvent` input references from the consolidated `events_data` message and call pools.
- Compatibility with Pandas 3.0 and DuckDB 1.5.

## 0.4.38 (25 May 2026)

- Update `inspect-ai` dependency to 0.3.226
- Update `inspect-swe` dependency to 0.2.56
- Bugfix: Correct resolution of relative paths in transcript database index.

## 0.4.37 (22 May 2026)

- Observe: OpenAI Chat Completions and Responses API calls that fail before any usable response now produce a `ModelEvent` instead of being dropped.
- Structured generate: Warn model for orphan tool_use in structured_generate retry loop.
- Enumerate all CSV, YAML, and JSON files when looking for validation sets (don't skip gitignored files).
- LLM Scanner / messages API: Sizing segments now subtracts the rendered scanner template's tokens from the per-segment budget, so long templates no longer push the prompt past `context_window`.
- Bugfix: Serialize metadata flds with pydantic_core.to_json
- Include task_id and task_repeat in validations data files (as optional informational fields)
- Scout View: Refine scanner result header and All Scores dialog
- Scout View: Don't allow malformed metadata to blow up entire scan (#245)
- Scout View: Refine scanner result header and All Scores dialog (#243)
- Scout View: Stop polling scans list (#234)
- Scout View: Redesign MetaDataGrid with section cards and striping (#228)
- Scout View: Prevent horizontal scroll on messages tab (#225)
- Scout View: Scout scan UI fixes and negative filter (#226)
- Scout View: Refine scanner result header and All Scores dialog
- Scout View: Support custom role labels for transcript message rendering.
- Bugfix: Stop doing blocking S3 file I/O on hot paths.
- Bugfix: Resolve nested schema references for `AnswerStructured`.

## 0.4.35 (16 May 2026)

- LLM Scanner: `generate_answer()` and `structured_generate()` accept `context_tools` — additional `ToolInfo` definitions declared in the request but never invoked (`tool_choice` forces the answer tool for structured answers and is `"none"` for textual answers). This lets callers pass a `prompt` containing prior `tool_use` blocks (e.g. when asking a follow-up question about an existing transcript) without the API rejecting the request for referencing undeclared tools.
- Transcript: Add `span_tools()` alongside `span_messages()` to extract the union of `ToolInfo` definitions (deduped by name, last-seen wins) from a `Timeline`/`TimelineSpan`/`list[Event]`. Useful for callers that replay or interrogate a recorded conversation and need to re-declare the tools that were in scope.
- Scan results: Fix `TypeError: int() argument must be ... not 'NAType'` raised by `_expand_resultset_rows` when aligning an all-NA pyarrow column to a non-nullable numpy numeric dtype. Falls back to object dtype when the target dtype cannot hold NA.
- LLM Scanner: On timeline scans, reduce within-span chunks to one Result per span before wrapping in a resultset; custom reducers now fire on chunked spans (#431).
- LLM Scanner: `ResultReducer.llm()` now uses the synthesizer's own reasoning as the reduced `Result.explanation`, instead of a `[Segment N]` concat of the per-chunk explanations. The synthesis prompt also instructs the model to preserve `[M1]`-style message citations so the reduced explanation stays traceable to the merged references.

## 0.4.34 (12 May 2026)

- Refactor scan panel display for use in Inspect task display. 

## 0.4.33 (11 May 2026)

- Scanning: Expose recorder primitives for inspect_ai eval_set scanner integration.
- Observe: Stream-capture wrappers now emit the accumulated partial response when the underlying SDK stream raises mid-iteration (e.g. `overloaded_error`, connection reset, content-filter `error` SSE event). The resulting `ModelEvent` carries the partial output with `error` set; OpenAI mid-stream errors whose `code` indicates moderation (`invalid_prompt`, `content_policy_violation`, `content_filter`, `cyber_policy`) are mapped to `stop_reason="content_filter"`.
- Scout view: Dark mode in scout viewer (#165)
- Scout view: Improve narrow-width viewing (#209)
- Scout view: Outline: align close icon with title and make rootHeader sticky (#197)
- Scout view: fix model retry event ordering (#189)

## 0.4.32 (06 May 2026)

- LLM Scanner: Redefine `depth` semantics for timeline scanning. `depth` now counts levels of *scannable* spans (top-level agents/solvers and their scannable descendants).

## 0.4.29 (05 May 2026)

- Transcripts: Treat directories with `.eval` files as an eval log collection (presence of `.parquet` no longer prevails).
- Dependencies: Sync to semaphore changes in Inspect v0.3.217.
- Bugfix: Exit non-zero when `--fail-on-error` and scan does not complete.
- Bugfix: Always reset text progress indicator when job completes.

## 0.4.28 (29 April 2026)

- LLM Scanner: Send default-template prompts as two content blocks (preamble + transcript / per-scanner tail) with `cache_prompt=True`. On Anthropic, the shared-prefix block is marked for caching so multiple scanners on the same transcript share a cache entry.
- LLM Scanner: `template` parameter accepts a `tuple[str, str]` of `(prefix, suffix)` to opt custom templates into the same two-block cache-aware rendering. Passing a single `str` keeps the legacy single-block behavior unchanged.
- Scanners: Run the first scanner alone for each transcript; release the rest only after it completes. Lets the lead's generate populate the prompt cache so followers hit the warm cache.
- Scanner as Scorer: When `Result.value` is `None` but the result includes an answer, explanation, or metadata, return a `NOANSWER` score that preserves those fields instead of dropping the score entirely.
- `generate_answer()` / `structured_generate()`: add `config: GenerateConfig | None` parameter for per-call overrides (e.g. `cache`), so callers no longer need to mutate or copy the role `Model` to set generation options. `parallel_tool_calls` remains forced to `False` for structured answers.
- Scout View: Improve message collapse behavior.
- Scout View: Fade out bottom of truncated expandable panels to indicate more content below.
- Scout View: Fix timeline error markers incorrectly flagging every model and tool event.
- Scout View: Store task list filter/sort state independently per scope (Tasks vs Folders, individual folders).
- Scout View: Add Tokens and Duration columns to samples list.
- Scout View: Detect additional todo/task tool names (for inspect deepagent).
- Scout View: Default expand transcripts to show branches.
- Scout View: Fix transcript scroll-to-event navigation for short event lists.
- Scout View: Branch-aware citation navigation in transcript view with deep-linking via `?message=<id>`.
- Scout View: Fix double borders on root elements of transcript.
- Scout View: Improve expandable panel height measurement and button visibility.
- Scout View: Display approvals within tool calls; improve formatting of rejections and long approvals.

## 0.4.27 (20 April 2026)

- Scanner as Scorer: Modify format for improved API for view client.
- Scanner as Scorer: Write sentinel value so view client can detect scanner content.
- Scout View: Fix error when attempting to collapse all or expand all events in transcripts.
- Scout View: Improvements to expand / collapse behavior in transcripts.
- Scout View: Don't show empty entries in messages view when a message is retried.
- Bugfix: resolve transcript_score types to string when resuming scans.

## 0.4.26 (15 April 2026)

- Utilities: Export `message_as_str` function.
- Utilities: Add `format` option to `messages_as_str` function ("text", "json", or "list").
- Scout View: Consolidate transcript viewer to shared component. Miscellaneous fixes and improvements.

## 0.4.25 (04 April 2026)

- Scanners: Distinguish thinking, thinking summary, and redacted thinking when rendering messages for scanners.
- Scanners: Surround assistant messages with `prefill=True` in metadata with `<prefill>` tag when rendering messages for scanners.
- Scanners: Match references across all fields in scan result.
- Metrics: Filter out NaN metrics (occurs when all scan results are errors).
- Metrics: Filter out non-numeric keys from scanner values when computing scanner metrics.
- Timelines: Ensure that all events are loaded from reading timelines.
- Timelines: Update to use new timeline branch scheme from inspect-ai.
- Timelines: Add `label_for_id` option to `message_numbering()` function.
- Modules: Rename `async` module to `aio`.
- VS Code Integration: Fix regression displaying Scout View in VS Code.
- Scout View: Show tooltip for array or object values which have been truncated.
- Scout View: Improve citation matching in results view.

## 0.4.23 (25 March 2026)

- Add timeline types to `@scanner` decorator overloads.
- Scout View: Fix white circle over compaction markers.
- Bugfix: Handle excluded input column in event expansion.
- Bugfix: Always truncate error file on resume to prevent stale errors.

## 0.4.22 (20 March 2026)

- Transcripts: Use `events_data` to reduce memory and storage requirements of `events`.
- Summary: Count only positive values in resultset aggregation.
- Summary: Reset summary state on new scan init to prevent accumulation across scans.
- Recorder: Preserve error file on scan resume instead of truncating.

## 0.4.21 (16 March 2026)

- Scanner as scorer: Forward timelines from eval sample to scanner if requested.
- Scout View: Correctly display timelines in results view.
- Scout View: Show dictionary-based metriecs in scanner sidebar.
- Scout View: Bundle `dist/` assets during packaging.

## 0.4.20 (16 March 2026)

- LLM Scanner: Automatic transcript segmentation by context window with configurable compaction handling.
- LLM Scanner: `AnswerMultiLabel(allow_none=True)` lets the model respond with `ANSWER: NONE` when no labels apply.
- Scanner Tools: `generate_answer()` automatically retries with format feedback when the model's response can't be parsed.
- Scanner Tools: `message_numbering()`, `scanner_prompt()`, `generate_answer()`, and `parse_answer()` functions for building custom scanners with fine-grained control.
- Scanner Tools: `ResultReducer` for reducing results from multiple transcript segments into single results, with built-in majority and LLM-based reducers.
- Scanner Tools: `transcript_messages()`, `segment_messages()`, and `span_messages()` functions for extracting and segmenting transcript messages.
- Transcript DB: `claude_code()` source for importing transcripts from Claude Code session logs. Supports filtering by project, session, and time range, session merging, and image extraction.
- CLI: `scout import` command for importing transcripts from registered sources into Scout projects.
- Serialization: Use `pa.large_string` for string types to support larger column/file sizes. 
- Multiprocessing: Improve handling of model instances with multiprocessing serialization.
- Transcripts: unthin `target` and and add `scores` from sample JSON.
- Transcripts: Set row group size to 25 (specify as rows not bytes).
- Transcripts: Address DuckDB 1.5 compatibility issue w/ mixed type CASE expressions.
- Transcripts: Switch over to async ZIP modules (`async_zip`, `zip_common`, `compression`, `compression_transcoding`, `async_bytes_reader`) that have migrated to `inspect_ai`.
- Transcripts: Remove parquet encryption (not used + issues w/ DuckDB 1.5).
- Transcripts: Ensure that all documented schema columns exist when running transcript queries.
- Observe: Prevent transcript index staleness/warning from occurring when running parallel observe contexts.
- Scout View: Properly sort scanner results using the value type.
- Scout View: Enable minification and caching of view static assets.
- Scout View: Fix issue rendering transcript events when showing the validation panel.
- Scout View: Add 'None' option to column chooser to unselect all columns.
- Bugfix: Fix early-exit bug the failed to unthin `sample_metadata`

## 0.4.19 (17 February 2026)

- LLM Scanner: Store model stop_reason result metadata.
- Scout View: Fix incorrect behavior when attempting to view scanner results with result sets.

## 0.4.18 (14 February 2026)

- Bugfix: Fix token counting when a single worker task processes multiple scans sequentially.

## 0.4.17 (13 February 2026)

- Transcript DB: Improve Anthropic and Google tool call capture for `pheonix()` transcript source.

## 0.4.16 (13 February 2026)

- Transcript DB: `phoenix()` transcript source for importing transcripts from Arize Phoenix.

## 0.4.15 (12 February 2026)

- Scout View: Support for displaying cost limits.

## 0.4.14 (12 February 2026)

- Scout View: Improve display of large dictionary scan values.
- Enable customization of the scan buffer directory via `SCOUT_SCANBUFFER_DIR` environment variable.
- Bugfix: Fix answer parsing when LLM echoes "Answer:" in reasoning before the actual answer marker.

## 0.4.13 (11 February 2026)

- Validation: Support for applying validation labels in Scout View.
- Compatibility with latest release of the Inspect VS Code Extension.

## 0.4.12 (09 February 2026)

- Scoring: Apply content filter for scanners when using them as Inspect scorers.
- Add `SampleMetadata` class for typed access to Inspect eval log metadata fields.
- Add support for Inspect `CompactionEvent` and display of native compaction data from OpenAI and Anthropic.
- Add "store" event to `EventType` enumeration.
- View Server: Add optimized `/transcripts/{dir}/{id}/info` and `/transcripts/{dir}/{id}/messages-events` endpoints for fetching transcript data. The `messages-events` endpoint streams raw (potentially compressed) JSON for improved performance.
- Bugfix: Eliminate problem with stale transcript status when deleting validation cases.

## 0.4.11 (29 January 2026)

- Projects: Always read `scout.local.yaml` even if there is no `scout.yaml` file.
- Projects: Always apply project level `filter` to scans (AND combine with scan filters).
- Validation: Label validation is now binary: validate `true` if the label is present with a truthy value; validate `false` if the label is not present or has only falsey values.
- Scan Results: Add `exclude_columns` parameter for reading parquet reuslts to optionally reduce memory usage.
- Scan Results: Pre-fetch optimization for S3/remote parquet files.
- Transcript DB: [observe()]([transcript database schema](https://meridianlabs-ai.github.io/inspect_scout/db_capturing.html).) decorator/context manager for writing transcripts based on observed LLM generations.
- Transcript DB: `langsmith()` and `logfire()` transcript sources for importing transcripts from LLM observability systems.

## 0.4.10 (21 January 2026)

- Scanning: Implement significant scanning performance improvement when scanning eval logs and events are unneeded.
- Scan config: Set 'model' to `None` if no model is specified.
- Scan config: Deprecate use of environment variables for config (in favor of project config).
- Scout View: Move 'Project' UI button to main activity bar.

## 0.4.9 (20 January 2026)

- Bugfix: Don't check index coverage when running with an active limit or other query filter.
- Bugfix: Correctly normalize relative database file paths.

## 0.4.8 (18 January 2026)

- Validation: Add support for defining and using named splits (e.g. 'dev', 'test') for validation data.
- Validation: Add support for specifying per-case predicates within validation data.
- Add `message_count` as standard transcript metadata field.
- Bugfix: Correct async generator cleanup in AsyncBytesReader.

## 0.4.7 (16 January 2026)

- Scout View: Editing UI for project settings.
- Scanning: Apply model config when resuming scans.
- Transcript DB: Warn when there is no index or the index is out of date.
- Validation: Improve error messages and documentation; deprecate (with warning) headerless CSVs.
- CLI: Add `scout --version` to print current scout version.

## 0.4.6 (08 January 2026)

- LLM Scanner: Add `value_to_float` option to for converting model reported values to numeric.
- Projects: Support local project config in `scout.local.yaml`.
- Transcripts: Enable use of SQL for specifying filters.
- Transcripts: Add `filter` field to scan job and project config.
- Scanning: Add `tool_callers()` helper function for mapping tool_call_id to assistant message.
- Rename `--results` option to `--scans`. 
- Bugfix: Avoid `UnboundLocalError` by importing Inspect AI batch reporting functions directly.
- Bugfix: Fix issue with reading large numbers of rows from transcript database.

## 0.4.5 (03 January 2026)

- [Projects](https://meridianlabs-ai.github.io/inspect_scout/projects.html) for centrally managing scanning configuration.
- [Grep Scanner](https://meridianlabs-ai.github.io/inspect_scout/grep_scanner.html) for pattern-based scanning of transcripts.
- Scanning: Add `--dry-run` option for previewing scanner counts.
- Scanners: Fixup type annotations in @scanner decorator.
- Display: Add text progress and metrics support to `display="log"` mode.
- Transcript DB: Don't remove orphaned data files.
- Transcript DB: Handle duplicate transcript ids while indexing.
- Transcript DB: Remove redundant TranscriptSource class (covered by AsyncIterable already).
- Bugfix: Store relative paths in transcript database index.

## 0.4.4 (24 December 2025)

- Bugfix: Restore compatibility with v1 view server API.

## 0.4.3 (22 December 2025)

- Add more standard fields to the [transcript database schema](https://meridianlabs-ai.github.io/inspect_scout/db_schema.html).
- Add an optional index to transcript database for higher performance queries on very large databases.
- Add `as_json` option to `messages_as_str` for JSON output format.
- Persist transcripts.where() clauses as part of scan specification.
- Bugfix: Fix LLM answer parsing for decimals, negatives, and markdown.

## 0.4.2 (14 December 2025)

- Scanning: Switch from `dill` to `cloudpickle` and restore default `max_processes` to 4 after resolving multiprocessing serialization issues.
- Track scan job completion status explicitly in the filesystem (vs. merely looking at whether buffer dir exists).
- Transcript databases: Include all `.parquet` files in directory (don't require `transcripts_` prefix).

## 0.4.1 (12 December 2025)

- Scan jobs: Correct resolution order for options (CLI, then scanjob config, then environment variables).
- Scanning: Restore default `max_processes` to 1 while we resolve some multiprocessing serialization issues.

## 0.4.0 (11 December 2025)

- Initial release.
