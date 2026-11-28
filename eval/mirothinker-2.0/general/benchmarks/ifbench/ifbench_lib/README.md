# Vendored IFBench instruction checkers

The four modules here are copied unchanged from OpenCompass 0.5.4 (commit b6d2324,
`opencompass/datasets/IFBench/`, added in OpenCompass PR #2354), which in turn vendors the checkers of
[allenai/IFBench](https://github.com/allenai/IFBench) on top of Google Research's IFEval evaluation library. The
license headers (Apache-2.0, Allen Institute for AI / Google Research) are kept in every file.

The only edit: the absolute `opencompass.datasets.IFBench.<module>` imports became relative imports (three lines).
Do not change anything else; grading must stay identical to OpenCompass.

Runtime needs (see the domain README): `nltk` with the `punkt_tab`, `stopwords` and
`averaged_perceptron_tagger_eng` resources, `emoji`, `syllapy`. When a resource or package is missing the checkers
do not fail, they quietly judge the affected instructions as not followed, so `ifbench` checks them in `validate()`.
