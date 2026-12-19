import { api } from '../api.js?v=persona-hashtags-20261121-1'
import { h, clear, empty, field, card, toast, guard, spinner } from '../ui.js?v=persona-hashtags-20261121-1'
import { rhythmEditor } from '../rhythm.js?v=persona-hashtags-20261121-1'
import { examplesEditor } from '../examples.js?v=persona-hashtags-20261121-1'

export default async function renderPersonas() {
  let [personas, channels] = await Promise.all([api.personas(), api.channels()])
  const state = { active: personas[0] || null }
  let modelCatalog

  const listBox = h('aside', { class: 'persona-list' })
  const detailBox = h('div', { class: 'persona-editor' })

  function drawList() {
    clear(listBox)
    listBox.appendChild(h('button', {
      class: 'primary', style: { width: '100%', justifyContent: 'center', marginBottom: '8px' },
      onClick: guard(async () => {
        const name = prompt('Name der Stilvorlage?')
        if (!name) return
        const p = await api.createPersona({ name, language: 'de' })
        personas.push(p); state.active = p; drawList(); drawDetail()
      }),
    }, '+ Neue Stilvorlage'))

    if (!personas.length) { listBox.appendChild(empty('Noch keine Stilvorlagen.')); return }
    for (const p of personas) {
      listBox.appendChild(h('button', {
        style: {
          width: '100%', justifyContent: 'flex-start', marginBottom: '3px',
          background: state.active && state.active.id === p.id ? 'var(--bg-2)' : 'transparent',
          borderColor: state.active && state.active.id === p.id ? 'var(--line)' : 'transparent',
        },
        onClick: () => { state.active = p; drawList(); drawDetail() },
      }, h('span', {}, p.name, h('div', { class: 'hint' }, p.language))))
    }
  }

  function drawDetail() {
    clear(detailBox)
    const p = state.active
    if (!p) { detailBox.appendChild(empty('Keine Stilvorlage ausgewählt.')); return }

    const name = h('input', { value: p.name })
    const bio = h('textarea', {}); bio.value = p.bio || ''
    const tone = h('textarea', {}); tone.value = p.tone_guidelines || ''
    const sys = h('textarea', { style: { height: '190px', fontFamily: 'ui-monospace, monospace', fontSize: '12px' } })
    sys.value = p.system_prompt || ''
    const mediaSys = h('textarea', { style: { height: '190px' }, placeholder: 'Beschreibe den gewünschten Stil deiner Bildposts.' })
    mediaSys.value = p.media_system_prompt || ''
    const lang = h('input', { value: p.language })
    const emoji = h('select', {}, ...[['none', 'keine'], ['sparse', 'sparsam'], ['liberal', 'großzügig']]
      .map(([v, l]) => h('option', { value: v, selected: v === p.emoji_policy }, l)))
    const temp = h('input', { type: 'number', step: '0.1', value: p.temperature })
    const model = h('select', {}, h('option', {value: ''}, 'Standardmodell'))
    if (p.model_override) model.add(new Option(p.model_override, p.model_override, true, true))
    modelCatalog ??= api.openrouterModels().catch(() => null)
    modelCatalog.then(catalog => {
      if (!catalog?.models?.length) {
        const unavailable = new Option('Modellliste nicht verfügbar', '')
        unavailable.disabled = true
        model.add(unavailable)
        return
      }
      for (const entry of catalog.models) {
        if (entry.id !== p.model_override) model.add(new Option(entry.name || entry.id, entry.id))
      }
    })
    const forbidden = h('input', { value: (p.forbidden_topics || []).join(', ') })
    const hashtags = h('input', { value: (p.hashtag_pool || []).join(', '),disabled:p.generate_separate_hashtags===false })
    const separateHashtags = h('input',{type:'checkbox',checked:p.generate_separate_hashtags!==false,'aria-label':'Hashtags zusätzlich im separaten Feld erzeugen'})
    separateHashtags.addEventListener('change',()=>{hashtags.disabled=!separateHashtags.checked})
    const ctas = h('input', { value: (p.cta_pool || []).join(' | ') })
    const rhythm = rhythmEditor({ value: p.daily_rhythm || '' })
    const textExamples = examplesEditor(p, { kind: 'text' })
    const mediaExamples = examplesEditor(p, { kind: 'image' })

    const save = guard(async () => {
      const updated = await api.updatePersona(p.id, {
        name: name.value,
        bio: bio.value,
        tone_guidelines: tone.value,
        system_prompt: sys.value,
        media_system_prompt: mediaSys.value,
        language: lang.value,
        emoji_policy: emoji.value,
        temperature: Number(temp.value),
        model_override: model.value || null,
        forbidden_topics: forbidden.value.split(',').map((t) => t.trim()).filter(Boolean),
        hashtag_pool: hashtags.value.split(',').map((t) => t.trim()).filter(Boolean),
        generate_separate_hashtags:separateHashtags.checked,
        cta_pool: ctas.value.split('|').map((t) => t.trim()).filter(Boolean),
        daily_rhythm: rhythm.value,
      })
      Object.assign(p, updated)
      window.CreatorStudioLive?.saved(detailBox)
      toast.ok('Post-Stil gespeichert')
      drawList()
    })

    // ---- Playground ----
    const chanSel = h('select', { style: { width: '260px' } },
      ...channels.map((c) => h('option', { value: c.id }, `${c.display_name} (${c.platform})`)))
    const out = h('div', { class: 'col' })
    const testBtn = h('button', {}, 'Testen')
    testBtn.addEventListener('click', guard(async () => {
      if (!chanSel.value) { toast.error('Kein Kanal vorhanden'); return }
      clear(testBtn).appendChild(spinner()); testBtn.disabled = true
      try {
        const r = await api.generate({ channel_id: chanSel.value, variants: 3 })
        clear(out)
        for (const v of r.variants) {
          out.appendChild(h('div', { style: { border: '1px solid var(--line)', borderRadius: '8px', padding: '8px 10px' } },
            v.text,
            h('div', { style: { color: '#818cf8', fontSize: '12px', marginTop: '4px' } },
              (v.hashtags || []).map((t) => '#' + t).join(' ')),
            v.issues && v.issues.length
              ? h('div', { style: { color: 'var(--warn)', fontSize: '12px' } }, v.issues.join(', '))
              : null))
        }
      } finally {
        clear(testBtn).appendChild(document.createTextNode('Testen')); testBtn.disabled = false
      }
    }))

    const textPanel = h('div', { class: 'stack persona-post-panel', role: 'tabpanel', id: 'persona-text-panel' },
      card('Text-Post', field('Systemprompt für Textposts', sys)),
      card('Tagesrhythmus', h('p', { class: 'hint' },
        'Gilt ausschließlich für Textposts und berücksichtigt deren geplante Uhrzeit in der Zeitzone des Kanals.'), rhythm.node),
      card('Beispielposts für Textposts', textExamples.node))
    const mediaPanel = h('div', { class: 'stack persona-post-panel', role: 'tabpanel', id: 'persona-media-panel', hidden: true },
      card('Medien-Post', field('Systemprompt für Medienposts', mediaSys),
        h('p', { class: 'hint' }, 'Medienposts beziehen sich nur auf den Bildinhalt. Tageszeit, Tagesrhythmus und Tagesthema werden nicht verwendet.')),
      card('Beispielposts für Medienposts', mediaExamples.node))
    const postTypeTabs = h('div', { class: 'row persona-post-tabs', role: 'tablist', 'aria-label': 'Postart' })
    for (const [label, panel] of [['Text-Post', textPanel], ['Medien-Post', mediaPanel]]) {
      const button = h('button', { type: 'button', role: 'tab', class: 'chip' + (panel === textPanel ? ' on' : ''),
        'aria-selected': String(panel === textPanel), 'aria-controls': panel.id, id: panel.id + '-tab',
        onClick: () => {
          textPanel.hidden = panel !== textPanel
          mediaPanel.hidden = panel !== mediaPanel
          for (const tab of postTypeTabs.children) {
            const active = tab === button
            tab.classList.toggle('on', active)
            tab.setAttribute('aria-selected', String(active))
          }
        },
      }, label)
      panel.setAttribute('aria-labelledby', button.id)
      postTypeTabs.appendChild(button)
    }

    textPanel.appendChild(card('Text-Post testen',
      h('p', { class: 'hint' }, 'Verwendet die gespeicherten Einstellungen der Stilvorlage des gewählten Kanals.'),
      h('div', { class: 'row', style: { marginBottom: '10px' } }, chanSel, testBtn), out))

    detailBox.appendChild(h('div', { class: 'stack' },
      h('h1', { style: { margin: 0, fontSize: '20px' } }, p.name),
      h('div', { class: 'grid c2' },
        h('div', {},
          field('Name', name),
          field('Kurzbeschreibung', bio),
          field('Tonalität', tone),
          h('div', { class: 'grid c3' },
            field('Sprache', lang),
            field('Emojis', emoji),
            field('Temperatur', temp),
          ),
          field('OpenRouter-Modell (leer = Standard)', model),
        ),
        h('div', {},
          field('Verbotene Themen (kommagetrennt)', forbidden),
          field('Hashtag-Pool', hashtags),
          h('label',{class:'inline'},separateHashtags,'Hashtags zusätzlich im separaten Feld erzeugen'),
          h('p',{class:'hint'},'Ausschalten, wenn dein Prompt die Hashtags bereits im Caption-Text erzeugt. Gilt beim nächsten Generieren und Neuerzeugen. Bestehende Posts und manuell eingetragene Hashtags bleiben unverändert. Der Hashtag-Pool bleibt gespeichert.'),
          field('CTA-Pool (mit | trennen)', ctas),
        ),
      ),
      postTypeTabs,
      textPanel,
      mediaPanel,
      h('button', { class: 'primary', onClick: save }, 'Post-Stil speichern'),
    ))
  }

  drawList(); drawDetail()

  const livePage = h('div', { class: 'page persona-layout' }, listBox, detailBox)
  livePage.refresh = async () => {
    const data = await Promise.all([api.personas(), api.channels()])
    if (window.CreatorStudioLive.busy()) return false
    ;[personas, channels] = data
    drawList()
    if (window.CreatorStudioLive.dirty(detailBox)) return false
    const active = personas.find(p => p.id === state.active?.id) || personas[0] || null
    if (JSON.stringify(active) !== JSON.stringify(state.active)) { state.active = active; drawDetail() }
  }
  return livePage
}
