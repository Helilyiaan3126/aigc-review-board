# Changelog

## [0.1.0] - 2026-11-30

### Added
- Initial public open-source release of **AIGC Director Review Board**.
- Decoupled shot catalog, legacy workflow map, and asset paths into `config.json` / `config.example.json`.
- Zero-dependency HTTP server (`server.py`) with HTTP 206 Range streaming, atomic director state persistence, and CSV/JSON export.
- Included synthetic `demo_project/` fixture and `unittest` test suite (`tests/test_review_board.py`).
- Added bilingual documentation (`README.md`, `README_CN.md`), MIT `LICENSE`, hygiene scanner, and `.github/ci.yml.example`.
