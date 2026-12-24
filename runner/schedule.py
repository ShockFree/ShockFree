import random


def make_schedule(branches, n_blocks, seed):
    rng = random.Random(seed)
    blocks = []
    for _ in range(n_blocks):
        order = list(branches)
        rng.shuffle(order)
        blocks.append(order)
    return blocks
