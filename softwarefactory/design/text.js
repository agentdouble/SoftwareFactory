(rules) => {
  const compact = value => value.replace(/\s+/g, ' ').trim()
  function selector(el) {
    if (el.id) return '#' + CSS.escape(el.id)
    const parts = []
    while (el && el !== document.body) {
      let part = el.localName
      const siblings = Array.from(el.parentElement?.children || []).filter(s => s.localName === part)
      if (siblings.length > 1) part += ':nth-of-type(' + (siblings.indexOf(el) + 1) + ')'
      parts.unshift(part)
      el = el.parentElement
    }
    return ['body', ...parts].join(' > ')
  }
  const rows = []
  for (const el of document.body.querySelectorAll('*')) {
    if (!(el instanceof HTMLElement) || !el.checkVisibility({opacityProperty: true, visibilityProperty: true})) continue
    if (el.closest('script,style,template,noscript,select option')) continue
    const style = getComputedStyle(el)
    const pieces = [...el.childNodes].filter(n => n.nodeType === Node.TEXT_NODE).map(n => compact(n.textContent)).filter(Boolean)
    if (el instanceof HTMLInputElement && el.type !== 'password') {
      if (['submit','reset','button','text','search','email','url','tel','number'].includes(el.type)) pieces.push(el.value || el.placeholder)
    }
    if (el instanceof HTMLTextAreaElement) pieces.push(el.value || el.placeholder)
    if (el instanceof HTMLSelectElement) pieces.push(el.selectedOptions[0]?.textContent)
    for (const pseudo of ['::before','::after']) {
      const content = getComputedStyle(el, pseudo).content
      if (content.startsWith('"') && content.endsWith('"')) pieces.push(content.slice(1,-1))
    }
    const text = compact(pieces.filter(Boolean).join(' '))
    const box = el.getBoundingClientRect()
    if (!text || !box.width || !box.height) continue
    if (box.width <= 1 && box.height <= 1 && (style.clipPath !== 'none' || style.overflow === 'hidden')) continue
    const path = selector(el)
    const region = el.closest('nav,header,main,aside,footer,dialog,section,form')
    const role = el.closest('button,a,label,h1,h2,h3,h4,[role]')
    rows.push({text, selector:path, declared:style.fontFamily.split(',')[0].trim().replace(/^["']|["']$/g,''),
      context:[region?.localName, region?.getAttribute('aria-label'), role?.getAttribute('role') || role?.localName || el.localName].filter(Boolean).join(' / '),
      x:Math.round(box.x), y:Math.round(box.y),
      forbidden:rules.some(r => compact(r.text) === text && el.closest(r.within))})
  }
  return rows
}
