# RepoMedic Localization Benchmark V1

Cases: 20

| Variant | Hit@1 | Hit@5 | Hit@10 | Symbol Hit@5 | Recall@10 | MRR(file) | MRR(symbol) |
|---|---:|---:|---:|---:|---:|---:|---:|
| B0_keyword | 0.45 | 1.0 | 1.0 | 0.0 | 1.0 | 0.6958 | 0.0 |
| B1_bm25 | 0.6 | 0.75 | 0.75 | 0.75 | 0.725 | 0.675 | 0.6167 |
| B2_bm25_stack | 0.5 | 0.75 | 0.75 | 0.75 | 0.725 | 0.625 | 0.5667 |
| B3_bm25_stack_graph | 0.5 | 0.9 | 0.9 | 0.9 | 0.9 | 0.6917 | 0.6 |
| B4_hybrid | 0.5 | 0.9 | 0.9 | 0.9 | 0.9 | 0.6917 | 0.5958 |

Hit@K 是任一 gold 文件命中；Recall@K 是多文件 gold 覆盖率；all_gold@10 是所有 gold 文件都被返回。

B0 是文件级关键词基线；B1-B4 为符号级。B0 在小仓库上 Hit@5 较高，但无法给出符号级证据。B2/B4 未在所有指标上优于 B1/B3，结果按实际记录保留，不修改 gold label 或删除不利案例。

Index avg: full=0.2709s, incremental=0.1782s, db=97894.4 bytes, symbols=8.0, edges=8.8.

该 benchmark 只评测检索/定位，不评测真实 LLM 修复成功率。
