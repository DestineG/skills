## Global Rules: Research & ML

Preset Canary: `RULES_CANARY_GLOBAL_RESEARCH_ML_V1`

### 1. Experiment Reproducibility
- Record exact model checkpoints, dataset versions, random seeds, hyperparameters, and git commit SHAs for every reported run.
- Separate raw immutable data from derived features and evaluation artifacts; never overwrite raw datasets in place.

### 2. Data & Evaluation Integrity
- Guard explicitly against train/validation/test leakage, label leakage, and inconsistent preprocessing across splits.
- Compare baselines under identical evaluation scripts, tokenizers, prompts, and hardware budgets; report both primary metrics and variance/sample size.

### 3. Resource & Compute Discipline
- Inspect dataset size, GPU memory, and estimated wall-clock time before launching long training or batch inference jobs; run a fast smoke slice first.
- Clean up temporary checkpoints and background processes when experiments finish or fail.

### 4. Honest Scientific Reporting
- Clearly distinguish observed empirical measurements from hypotheses or literature estimates.
- Report negative results, failed ablations, and confounding factors transparently without cherry-picking.
