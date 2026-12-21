# Domain lexicon and bigrams

This directory contains the built-in domain lexicon and next-word bigram
tables used by `ui/predictor.py`. All files are UTF-8 text with LF line
endings and one entry per line.

## Files

- `en.txt`: English domain words, one word per line, lowercase ASCII.
- `es.txt`: Spanish domain words, one word per line, including accented
  forms and voseo imperatives.
- `en.bigrams`: English word pairs with positive integer weights.
- `es.bigrams`: Spanish word pairs with positive integer weights.

## Formats

Lexicon files (`en.txt`, `es.txt`) contain one word per line. Words consist
only of Unicode letters. Blank lines and lines with other characters are
ignored by the loader. Matching folds accents and letter case, while the
suggestion inserts the original spelling from the file.

Bigram files (`en.bigrams`, `es.bigrams`) contain three whitespace-separated
fields per line:

```text
first_word second_word weight
```

`weight` is a positive integer. Higher weights are suggested first. Invalid
lines are ignored by the loader.

## Maintenance

Keep between 300 and 500 words in each lexicon file and between 150 and 300
pairs in each bigram file. Add words in their natural spelling (for example
proper system or area names with capitals, or accented verbs) so suggestions
insert the canonical form. Do not add duplicates that differ only by accents
or case.

## License and dedication

To the extent possible under law, the project authors have waived all
copyright and related or neighboring rights to the contents of this
directory (`en.txt`, `es.txt`, `en.bigrams`, `es.bigrams`) and dedicate them
to the public domain under the Creative Commons CC0 1.0 Universal
dedication (CC0-1.0): https://creativecommons.org/publicdomain/zero/1.0/

The frequency lists generated separately under `data/dict/` come from the
FrequencyWords project by hermitdave and are provided under CC-BY-SA 4.0;
see `data/dict/NOTICE.md` after running `scripts/fetch_dicts.py`.
