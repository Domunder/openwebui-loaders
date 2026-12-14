-- Makes Pandoc's Markdown compact: one line per table row, no HTML tables, no image files, no TOC links.

-- Everything in a table cell on one line; lists keep their markers, nested tables become "a, b; c, d"
local function inline(blocks)
  local out = pandoc.Inlines({})
  local function add(inlines, separator)
    if #inlines > 0 then
      if #out > 0 then
        if separator then out:insert(pandoc.Str(separator)) end
        out:insert(pandoc.Space())
      end
      out:extend(inlines)
    end
  end
  for _, b in ipairs(blocks) do
    if b.t == "BulletList" or b.t == "OrderedList" then
      for i, item in ipairs(b.content) do
        local marker = b.t == "BulletList" and "-" or (b.start + i - 1) .. "."
        local line = pandoc.Inlines({ pandoc.Str(marker), pandoc.Space() })
        line:extend(inline(item))
        add(line)
      end
    elseif b.t == "Table" then
      local simple = pandoc.utils.to_simple_table(b)
      table.insert(simple.rows, 1, simple.header)
      for _, row in ipairs(simple.rows) do
        local line = pandoc.Inlines({})
        for _, cell in ipairs(row) do
          local content = inline(cell)
          if #content > 0 and #line > 0 then line:extend({ pandoc.Str(","), pandoc.Space() }) end
          line:extend(content)
        end
        add(line, ";")
      end
    elseif b.t == "Div" or b.t == "BlockQuote" or b.t == "Figure" then
      add(inline(b.content))
    elseif b.t == "CodeBlock" then
      add(pandoc.Inlines({ pandoc.Code((b.text:gsub("%s*\n%s*", " "))) }))
    else
      add(pandoc.utils.blocks_to_inlines({ b }))
    end
  end
  return out
end

local function flat(blocks)
  local one_line = { Math = function(m) return pandoc.Math("InlineMath", m.text) end }
  return { pandoc.Plain(inline(blocks):walk(one_line)) }
end

function LineBreak()
  return pandoc.Space()
end

function Image(img)
  local alt = pandoc.utils.stringify(img.caption)
  return alt ~= "" and pandoc.Str("[Image: " .. alt .. "]") or {}
end

function Link(link)
  if link.target:sub(1, 1) == "#" then
    return link.content
  end
  link.attr = pandoc.Attr()
  return link
end

function Table(tbl)
  local rows = {}
  for _, r in ipairs(tbl.head.rows) do table.insert(rows, r) end
  for _, body in ipairs(tbl.bodies) do
    for _, r in ipairs(body.head) do table.insert(rows, r) end
    for _, r in ipairs(body.body) do table.insert(rows, r) end
  end
  for _, r in ipairs(tbl.foot.rows) do table.insert(rows, r) end

  -- A one-column table is a box or page layout, not data: keep its content as normal text
  if #tbl.colspecs == 1 then
    local out = pandoc.Blocks({})
    for _, r in ipairs(rows) do
      for _, c in ipairs(r.cells) do out:extend(c.contents) end
    end
    return out
  end

  -- Merged cells: the value is repeated, so that every row and column is complete on its own.
  -- Only a title across the whole table is written once.
  local grid = {}
  for y = 1, #rows do grid[y] = {} end
  for y, r in ipairs(rows) do
    local x = 1
    for _, c in ipairs(r.cells) do
      while grid[y][x] do x = x + 1 end
      for dy = 0, math.min(c.row_span, #rows - y + 1) - 1 do
        for dx = 0, c.col_span - 1 do
          grid[y + dy][x + dx] = (dx == 0 or c.col_span < #tbl.colspecs) and flat(c.contents) or {}
        end
      end
      x = x + c.col_span
    end
  end
  local lines, aligns, widths = {}, {}, {}
  for x = 1, #tbl.colspecs do aligns[x], widths[x] = pandoc.AlignDefault, 0 end
  for y = 1, #rows do
    lines[y] = {}
    for x = 1, #tbl.colspecs do lines[y][x] = grid[y][x] or {} end
  end
  local header = table.remove(lines, 1) or {}
  local result = pandoc.utils.from_simple_table(pandoc.SimpleTable({}, aligns, widths, header, lines))
  if tbl.caption.long and #tbl.caption.long > 0 then
    local out = pandoc.Blocks(tbl.caption.long)
    out:insert(result)
    return out
  end
  return result
end

-- Pandoc would write "5 \* 3 \< 20"; the backslashes get in the way of keyword search
local function unescaped(doc)
  return doc:walk({
    Str = function(s)
      if s.text:find("[%p]") and not s.text:find("|", 1, true) then
        return pandoc.RawInline("markdown", s.text)
      end
    end,
  })
end

-- HTML keeps the document title outside the body
function Pandoc(doc)
  local title = doc.meta.title and pandoc.utils.stringify(doc.meta.title) or ""
  local known = title == ""
  doc:walk({ Header = function(h) known = known or pandoc.utils.stringify(h) == title end })
  if not known then
    doc.blocks:insert(1, pandoc.Header(1, title))
  end
  return unescaped(doc)
end
