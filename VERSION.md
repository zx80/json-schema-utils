# JSON Schema Utils Versions

## JSU 1.0.6 on 2026-12-31

- pr: add _NO AI_ policy file copied from `yt-dlp` repository
- convert: add conversion options as comments to output
- convert: add compat models for OpenAPI 3.1.x
- jsu: factor out common model options

## JSU 1.0.5 on 2026-12-24

- convert: add compat variant for `geo`

## JSU 1.0.4 on 2026-12-21

- jsts: fix version filter

## JSU 1.0.3 on 2026-11-28

- jsts: rewrite runner for new JSTS common tests
- jsts: adapt script for handling formats
- runner: allow to test a single case object
- inline: better handle inlined references with internal ids
- runner: report file count with actual cases
- resolver: add intermediate memory cache

## JSU 1.0.2 on 2026-11-25

- various adjustements for github CI and git versioning
- pr: add test count

## JSU 1.0.1 on 2026-11-24

- attempt at fixing the CI on main

## JSU 1.0.0 on 2026-11-24

- front: add `--no-download` option
- python: please ruff, flake8
- tests: add github action script with Py _3.12_ to _3.14_
- pr: add a container for `jsu`

## JSU 0.9.24 on 2026-11-07

- front: add `jsu` front with subcommands
- front: support `jsu --version` and `jsu -v`
- dev: mostly comply with "ruff" advices, or ignore them

## JSU 0.9.23 on 2026-11-02

- convert: allow to download target model urls through resolver

## JSU 0.9.22 on 2026-11-01

- compile: fix stupid issue with overriding -o

## JSU 0.9.21 on 2026-11-01

- front: add nope mode to skip jmc call from `jsu-compile`

## JSU 0.9.20 on 2026-09-18

- jsts: fix issues related to stricter backend checks

## JSU 0.9.19 on 2026-09-13

- jtd: fix metadata handling in jm and js conversion

## JSU 0.9.18 on 2026-08-28

- sources: remove useless exec perms
- front: add jtd to jm converter
- front: add jtd to js converter
- front: improve `jsu-jtd` options
- jtd: check JTD validity before converting
- front: refactor script entry points and common options

## JSU 0.9.17 on 2026-08-05

- front: try to fix (again, again, again) version display under dev
- pr: add bowtie badges
- simplify: fix bad handling of `$defs` filter while inlining

## JSU 0.9.16 on 2026-07-30

- front: always recompute the version if possible
- convert: also cleanup markdown when computing hash id
- convert: add `ui5` native model

## JSU 0.9.15 on 2026-07-28

- convert: clarify `--fix` vs `--strict` impact under `--id`

## JSU 0.9.14 on 2026-07-27

- convert: use bug-compatible models under `--no-strict` with `--id`

## JSU 0.9.13 on 2026-07-13

- format: uri or uri-reference (RFC3986)

## JSU 0.9.12 on 2026-07-10

- front: add short option for `--backend`
- convert: fix property sharing which was having strange side effects

## JSU 0.9.11 on 2026-06-22

- fix overzealous `then`/`else` simplification which could ignore nested conditions

## JSU 0.9.10 on 2026-06-20

- front: reduce version verbosity
- convert: fix property override issue when distributing object onto `oneOf`
- front: look for schema file with suffixes
- simpler: fix `propertyNames` to `patternProperties` pattern

## JSU 0.9.9 on 2026-05-09

- front: try to recompute version when under dev
- front: do not show backend version for `jsu-model`
- doc: add a separate `VERSION.md` file

## JSU 0.9.8 on 2026-05-07

- front: add git hash to `--version` output
- front: also show `jmc` git hash if available
- front: use dynamic version extraction

## JSU 0.9.6 on 2026-04-25

- front: add `--precompiled` option forwarded to `jmc` backend

## JSU 0.9.5 on 2026-04-24

- front: allow to call scripts as a function

## JSU 0.9.4 on 2026-04-23

- reduce verbosity about `$vocabulary`

## JSU 0.9.3 on 2026-04-10

- tests with more languages: bowtie with C, JS, java, perl
- convert handle `not` by switching to `oneOf`
- convert fix missing escaping on string constants
- fix unintentional override of jmc options on forwarding
- refactor resolver stuff to reuse it for vocabularies
- support for $vocabulary by removing disactivated keywords
- make test runner report failures with status
- add `--format` to test runner
- compiler: set format default depending on vocabularies
- fix regex `[a|A]`… to `[aA]` to possibly `/a/i`
- fix regex with useless or missing parentheses
- stats: detect regex fixes `^foo|bla$`, `[x|X]`…
- format rely on extensions (color, rel jsonpt…)

## JSU 0.9.2 on 2026-03-13

- add `--runtime` option to show runtime directory

## JSU 0.9.1 on 2026-03-08

- improve conversion of int/float enums and consts
- improve conversion with mixed minContains/maxContains and other array constraints
- improve handling of patternProperties merging
- fix conversion of `json-model.schema.json`
- be listed on [bowtie](https://bowtie.report/)
- make `jsu-test-runner` accepts a single test object
- make `jsu-model` not pedantic by default (`--no-strict`)
- improve support for `unevaluatedProperties` on common use cases
- show default values on `--help`
- simpler possibly remove all-types lists

## JSU 0.9.0 on 2026-02-27

- improve _merge_ to reject some cases
- add `.in` extension support to JMC
- get 100% on _draft7_
- get 100% on _draft6_
- get 100% on _draft4_
- get 100% on _draft3_
- add implementation to [bowtie](https://docs.bowtie.report/en/stable/)
- improve `propertyNames` handling with defs, requires some refactoring
- cleanup direct uses of quote/unquote in simplify
- add `--loose` option for numbers
- add `--out file` option to `jsu-model`
