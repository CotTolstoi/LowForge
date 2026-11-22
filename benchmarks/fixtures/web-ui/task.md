# Benchmark task: accessible task filter

Implement the task-list filter in `app.js`. It must match query text case-insensitively against each item's title, description, or ID; trim surrounding query whitespace; preserve original item order; and return all items for an empty query. Wire the search input in `index.html` to the filter, keep an accessible label, and show the empty-state message when no items match.

Acceptance: `node tests/filter.test.js` passes and the page contains a labeled search input and an empty-state element. Do not add dependencies.
