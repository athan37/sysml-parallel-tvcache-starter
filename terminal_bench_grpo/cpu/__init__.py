"""CPU stand-in for the terminal-bench GRPO loop. It does not load a model.

``ScriptedPolicy`` returns a fixed bash script so tests can check advantages
and the cache without a GPU. The trainer that samples a model is
``terminal_bench_grpo.gpu``.
"""
