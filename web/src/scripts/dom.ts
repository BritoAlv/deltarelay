// All feature controllers resolve their elements from an explicit feature root.
// Missing markup fails once at mount time with a useful selector, instead of
// scattering nullable global getElementById() calls through render paths.
export function required<T extends Element>(root: ParentNode, selector: string): T {
  const value = root.querySelector(selector)
  if (!value) throw new Error(`Missing required dashboard element: ${selector}`)
  return value as T
}

export function requiredById<T extends Element>(root: ParentNode, id: string): T {
  const value = root.querySelector(`#${id}`)
  if (!value) throw new Error(`Missing required dashboard element: #${id}`)
  return value as T
}

export function text(scope: ParentNode, selector: string, value: string | number): void {
  required(scope, selector).textContent = String(value)
}

/** Update a list without detaching retained children just to set their order. */
export function orderChildren(parent: Element, children: readonly Element[]): void {
  const keep = new Set(children)
  for (const child of [...parent.children]) {
    if (!keep.has(child)) child.remove()
  }
  const active = parent.ownerDocument.activeElement
  const focused = active && parent.contains(active) ? children.find((child) => child.contains(active)) : undefined
  let next: Element | null = null
  for (let index = children.length - 1; index >= 0; index--) {
    const child = children[index]!
    if (child !== focused && (child.parentElement !== parent || child.nextElementSibling !== next)) parent.insertBefore(child, next)
    next = child
  }
}

/** Patch the session tables by session ID, including the buttons in retained rows. */
export function mountSessionRows(body: HTMLTableSectionElement): (markup: string) => void {
  let markup = ""
  return (nextMarkup) => {
    if (markup === nextMarkup) return
    markup = nextMarkup
    const preview = body.ownerDocument.createElement("tbody")
    preview.innerHTML = markup
    const rowSelector = "tr[data-session-row]"
    const existing = new Map([...body.querySelectorAll<HTMLTableRowElement>(rowSelector)].map((row) => [row.dataset.sessionRow, row]))
    const ordered = [...preview.querySelectorAll<HTMLTableRowElement>(rowSelector)].map((next) => {
      const row = existing.get(next.dataset.sessionRow)
      if (!row) return next
      if (row.className !== next.className) row.className = next.className
      for (const [index, cell] of [...row.cells].entries()) {
        const nextCell = next.cells[index]!
        const button = cell.firstElementChild
        const nextButton = nextCell.firstElementChild
        if (button?.localName === "button" && nextButton?.localName === "button") {
          for (const name of button.getAttributeNames()) {
            if (!nextButton.hasAttribute(name)) button.removeAttribute(name)
          }
          for (const { name, value } of [...nextButton.attributes]) {
            if (button.getAttribute(name) !== value) button.setAttribute(name, value)
          }
          if (button.innerHTML !== nextButton.innerHTML) button.innerHTML = nextButton.innerHTML
        } else if (cell.innerHTML !== nextCell.innerHTML) cell.innerHTML = nextCell.innerHTML
      }
      return row
    })
    orderChildren(body, ordered)
  }
}

/** Let pointer and Space activations finish before moving their targets. */
export function deferWhilePressed(root: HTMLElement) {
  const doc = root.ownerDocument
  const view = doc.defaultView ?? globalThis
  const listeners = new AbortController()
  const { signal } = listeners
  let pressed: number | "space" | null = null
  let release: ReturnType<typeof view.setTimeout> | undefined
  let deferred: (() => void) | null = null

  function press(event: Event, input: number | "space") {
    if (!(event.target as Element).closest("button, a[href], summary")) return
    view.clearTimeout(release)
    pressed = input
  }
  root.addEventListener("pointerdown", (event) => {
    if (event.isPrimary && event.button === 0) press(event, event.pointerId)
  }, { signal })
  root.addEventListener("keydown", (event) => {
    if (event.key === " " && !event.repeat) press(event, "space")
  }, { signal })
  function finish() {
    if (pressed === null) return
    view.clearTimeout(release)
    // The browser dispatches click after pointerup/keyup on the same target.
    release = view.setTimeout(() => {
      pressed = null
      const render = deferred
      deferred = null
      render?.()
    }, 0)
  }
  function finishPointer(event: PointerEvent) {
    if (event.pointerId === pressed) finish()
  }
  doc.addEventListener("pointerup", finishPointer, { signal, capture: true })
  doc.addEventListener("pointercancel", finishPointer, { signal, capture: true })
  doc.addEventListener("keyup", (event) => {
    if (event.key === " " && pressed === "space") finish()
  }, { signal, capture: true })
  view.addEventListener("blur", finish, { signal })

  return {
    defer(render: () => void): boolean {
      if (pressed === null) return false
      deferred = render
      return true
    },
    destroy() {
      listeners.abort()
      view.clearTimeout(release)
    },
  }
}
