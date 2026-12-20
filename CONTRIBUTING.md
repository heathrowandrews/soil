# Contributing

Thank you for helping improve Soil.

## Rules for changes
1. Keep the core on the Python standard library with zero required packages.
2. Never add cloud phone-home calls or automatic telemetry.
3. Keep all memory records sourced with revision history.
4. Run all tests before you open a pull request:

```sh
python3 -B -m unittest discover -s tests -v
```

5. Use clear, short sentences in docs and error messages.
