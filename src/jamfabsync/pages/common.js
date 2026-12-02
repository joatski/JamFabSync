// Shared by every JamFabSync page; put in place of the COMMON_JS marker when a page is served.

// A new element: el("div", {className: "x"}, child, "text", ...). Text is always set as text, never as HTML.
function el(tag, props, ...kids) {
  const e = document.createElement(tag);
  Object.assign(e, props || {});
  for (const k of kids) if (k != null) e.append(k);
  return e;
}

// Bytes in words: 1.27 GB, 850 MB, "?" when unknown.
function size(n) {
  if (n == null) return "?";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i < 2 ? Math.round(n) : n.toFixed(2)) + " " + u[i];
}

// Show which column a table is sorted by, and which way.
function markSorted(key, dir) {
  for (const th of document.querySelectorAll("th[data-sort]")) {
    th.classList.toggle("asc", th.dataset.sort === key && dir > 0);
    th.classList.toggle("desc", th.dataset.sort === key && dir < 0);
  }
}

// The note under a table about items the search or filters leave out (hidden when there are none).
function filteredNote(node, left) {
  node.hidden = !left;
  node.textContent = left + (left === 1 ? " item is" : " items are") + " not shown because of the current search / filters";
}

// Fab's hierarchy (type > category > sub-category ...), rebuilt from the items' paths (item.path, a list of
// names): adds an indented option per branch to a <select>, with how many items it holds (and their size, if
// sizeOf is given). Each item gets item.key; an item is under the option with value v when item.key.startsWith(v).
function categoryOptions(items, select, sizeOf) {
  const SEP = "\u0001";
  const key = parts => parts.join(SEP) + SEP;
  const tree = {children: {}};
  for (const i of items) {
    i.key = key(i.path);
    let node = tree;
    i.path.forEach((name, depth) => {
      node = node.children[name] || (node.children[name] =
        {name, depth, key: key(i.path.slice(0, depth + 1)), count: 0, size: 0, children: {}});
      node.count++;
      node.size += sizeOf ? sizeOf(i) || 0 : 0;
    });
  }
  (function add(node) {
    for (const child of Object.values(node.children).sort((a, b) => a.name.localeCompare(b.name))) {
      select.append(el("option", {value: child.key, textContent: "\u00a0\u00a0\u00a0\u00a0".repeat(child.depth) +
        child.name + "  (" + child.count + (sizeOf ? ", " + size(child.size) : "") + ")"}));
      add(child);
    }
  })(tree);
}
