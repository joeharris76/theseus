# Provenance

Theseus was extracted from BenchBox (`BenchBox-dev/BenchBox`) at commit `95c423c35efd3fb4962145bdc628006d5aaaad26`.

## History

- Releases v0.1.0 through v0.1.6 were proven to behave identically to the in-tree reviewer that was extracted, by running the same scenarios through both.
- From 0.1.7 on, releases rely on Theseus's own tests and its own gate. No parity run is recorded for them.

## Notices

- `LICENSE` is MIT. It carries the repository copyright and the BenchBox copyright notice of the extracted code (`Copyright (c) 2026 Joe Harris / BenchBox Project`), which the MIT license requires to be retained. The seeded files carry no per-file copyright or third-party license headers (checked with a case-insensitive search for `copyright` and `licen[sc]e` over `src/`).
- The wheel has no runtime dependencies. Its YAML parser is vendored pure Python: PyYAML 6.0.3, `lib/yaml/*.py` from the upstream sdist `https://files.pythonhosted.org/packages/05/8e/961c0007c59b8dd7729d542c61a4d537767a59645b82a0b521206e1e25c2/pyyaml-6.0.3.tar.gz` (sha256 `d76623373421df22fb4cf8817020cbb7ef15c725b9d5e45f17e189bfc384190f`, matching PyPI's published digest). The files sit byte-identical under `src/theseus_reviewer/_vendor/yaml/` except that `cyaml.py` (the libyaml binding) is omitted, so no C extension or ambient `yaml` can be loaded. Its MIT license (`Copyright (c) 2017-2021 Ingy döt Net`, `Copyright (c) 2006-2016 Kirill Simonov`) is retained as `src/theseus_reviewer/_vendor/yaml/LICENSE`. `tests/unit/test_vendored_yaml.py` pins the vendored file digest, and ruff excludes `_vendor`.
- OMP is not bundled or redistributed. It is installed from consumer-pinned, hash-verified sources (`install-omp`).
- The v0.2.6 row records the frozen source hash of the published `v0.2.6` release tag (`2900aa67639f792bce5a9abbe58f1c84ab3dd597`). A transient commit on `main` during multi-base gating development briefly carried a post-tag hash (`dc24431c...`) before it was restored; rebuilding from the `v0.2.6` tag yields `7476e99f...`.

## Frozen source hashes

The sha256 over the sorted lines `<path>\t<sha256 of file bytes>\n` for every tracked file under `src/theseus_reviewer/` at each tag.

| Release | Frozen source hash |
| --- | --- |
| v0.1.0 | `e8aaf67647f3a1bca1d85984c801c6e1c7720b0dd4d6118651c555312cdaab2f` |
| v0.1.1 | `e8aaf67647f3a1bca1d85984c801c6e1c7720b0dd4d6118651c555312cdaab2f` |
| v0.1.2 | `02e24ba5a2768bfc45325d442f06fa5d3e80b8fef7d1adecb2d4b548dd4c4c04` |
| v0.1.3 | `02e24ba5a2768bfc45325d442f06fa5d3e80b8fef7d1adecb2d4b548dd4c4c04` |
| v0.1.4 | `d9454bb1c8f8ccfc192eaebc730ada393774debe61443042878fe467f43e507a` |
| v0.1.5 | `91d8b8da5b387707b149d9f77d83e444b18a807824d6786ac0d76f1ecee4458f` |
| v0.1.6 | `91d8b8da5b387707b149d9f77d83e444b18a807824d6786ac0d76f1ecee4458f` |
| v0.1.7 | `87ed2d9b334c00db085a2ea68397537af2f7bbd9102fa46394f599e55771d8ee` |
| v0.1.8 | `7194dc4c2084bcc248195444b0270ae5ca2d3a95e9b20f7076a959c71af2f531` |
| v0.2.0 | `08f812f29e8338bf3d64387608a8c3e5844dabb0441732f05731eb5079eb2f2f` |
| v0.2.1 | `b08d7bdaffc2f6e2b2484616017cd44289e34f9d2b522090f19dae1880055cba` |
| v0.2.2 | `46ecf8d394358c2fe6f94b5946f73a07005c3a2b54e53c027a897645473b0b91` |
| v0.2.3 | `fa2a8e535658a0ff51f6f871e66e53389263d6ec5c3ed1671753b4c6cf4d762a` |
| v0.2.4 | `fa2a8e535658a0ff51f6f871e66e53389263d6ec5c3ed1671753b4c6cf4d762a` |
| v0.2.5 | `583b86b6f678dcd94206920715fb7796180cb9ffa2fa01f35a71c26551fb0c3b` |
| v0.2.6 | `7476e99f422d69c318fe4d6ee02e74df64d1cb0b023e37ae43b5227bc6a18a31` |
| v0.2.7 | `41ed0c6290765cfe27a3920023dee4d986f35ecd1dd5a6651841f1f1cec79608` |
| v0.2.8 | `76d34f7198f0c2c81340f8c2cde97426f801c4dcf13f668ef3fcca558e393d51` |
| v0.2.9 | `07fbfb1e42f1b7f4a9fe5c079e1a64daebc57160e341e5004325a9461960c2c5` |
| v0.2.10 | `cd4d784d32f388dfe6f42f6277e06cc9a6ddd66f2b2aa093d390ff2aec293215` |
| v0.2.11 | `2d9cbe99ca3187cfef5ee3b8e474eadabc3a29b7606a64650cb33f9422cf3f03` |
| v0.2.12 | `281cfbe5752216f08b2cffa0eed81490f6e1b20e48fda74c0696570b2be04be3` |
| v0.2.13 | `f276024d08012dd67259c003e34fb68dbeaf407715c0e065680f9a3a519d5055` |
| v0.2.14 | `24f2dfba9e11d884919cc6763b109744a83b6ce0a31503032879290fd343f30d` |
| v0.2.15 | `73fd4b5c7f5b94a928aefd1de0ce88429fe8508d7cd1a5f9d96445fd296dbf06` |
| v0.2.16 | `8205f7b03a5034296cd9aff36181b1d832ec95a2159704b5ce82f8f7d149c172` |
| v0.2.17 | `c3d1a31fef3ec4f8b16f6bb03b4571394bf4e111def71e5e8b7273551630627b` |
| v0.2.18 | `0ac03446f183a6e84b98651c8ce550aef59c4d99a5ed69fadd6c11fd0a2797b7` |
| v0.2.19 | `7a1583f98094c5a43f7557baff5bd28986dfb2eece9d97d8552e3b26316bcf00` |
| v0.2.20 | `7a1583f98094c5a43f7557baff5bd28986dfb2eece9d97d8552e3b26316bcf00` |
| v0.2.21 | `157a46ae303105081eda5c92de14597e58a9a0d527cc97187fe83fddf8c95298` |
| v0.2.22 | `d57c3798cd71475fc38b2ad7a08fc5ab922abdd8bfb9edfa98c3de662f35cec6` |
| v0.2.23 | `004838f8a37d52b582b5880e43ec4b1a40d0568c53946377ceacba24a4b7bdb6` |
| v0.2.24 | `e019b1f85a991247a8ae1d96a3eb9617626f6471ca239448e16852d7de90b313` |
| v0.2.25 | `299b931447e18c142070b75c82a260ad51e2be3172ea1e91da0ae5a7250438b2` |
| v0.2.26 | `02d8dfd5739d578ece68e98b94ad96bbc65b670f5692aca06d5dd6a638bd5c35` |
| v0.2.27 | `43f230b7f03b55e44859e58d61c6962bc6360bbd68ff4046bcbcdcf29119fdf1` |
| v0.2.28 | `81dab8c4538fbec901762a35e17d6ee728c81615921771800c0765c067f88102` |
| v0.3.0 | `4a484359b5070d3996645947c29ffb572d50ed2dc35e9560bf18cf9d51b8f9e3` |
| v0.3.1 | `55d7f6120f71a4ce613b08ce1d03df61eec8506e5cacb1530d8b1ed3a3cd7f19` |
| v0.3.2 | `d6f477cd89e21524d5a69deb156dd8bba68d0f6a92ac290010ad14a205481048` |
| v0.3.3 | `f093d7ce14e62321e204992502cf6da9befe7a77d525ab6b896023b9b5ac7d5f` |
| v0.3.4 | `5ce73342b01136cbed91b08a1e161a0f4e8499cb013b68a57cfded730a9d3c78` |
| v0.3.5 | `41ee5b3eaf28647a3cc0c4ad7b51f1fd524addebcf354ab7380d46f7c7eabf11` |
| v0.3.6 | `bab617b3f2388e4a645c1a8ea632418783727ba58306821734a377f0b17565a8` |
| v0.3.7 | `35ab8247edcd63fa36d426906d885c4750ea70fd695648a078a6ae06aa4e05ef` |
| v0.3.8 | `e9432a95433eafefdb2ceaf13f5332ce84b31028bb78405045716a9616fe15df` |
| v0.3.9 | `f3d4780a2a26279cff7cd44b884768ea3d9ea68c09c515abb6ac4da890bf322a` |
| v0.3.10 | `2ebca66d5cfe76b1681393afe4ab12e366a461cd7d1b85c2bf931340e113a272` |
| v0.3.11 | `2ebca66d5cfe76b1681393afe4ab12e366a461cd7d1b85c2bf931340e113a272` |
| v0.3.12 | `f129fa2371453b9da4f2f4e5a5260708a2a7e28d95e0ff5b5139485da6ff02e4` |
| v0.3.13 | `7f8b9d29b9136b2199226c2fe6bda19605902eb85c17aa4d38cb4272b98328d8` |
| v0.3.14 | `724da183c5e4d85ff72008ef7a097b660c9500cc208b9812f0bea2293d90f0fd` |
| v0.3.15 | `b42c1229085c814f3c91b52485107a5ecb6bd49026bc550ddedc16d565239e6e` |
| v0.3.16 | `c405604cda444f61bf367d583e7a45a222483a03e122ded3cd5451cdb6918545` |
| v0.3.17 | `c405604cda444f61bf367d583e7a45a222483a03e122ded3cd5451cdb6918545` |
| v0.3.18 | `66c5b154a8b20698a2a226c18b279dfe40b734337b10fcb4f2608bdba4bc76f0` |
