import { commonOverview, systemOverview } from '/autoposter/js/pages/settings.js?v=settings-structure-20261120-2'
import { api } from '/autoposter/js/api.js'
const providerChoice = document.querySelector('[name="llm_provider"]')
if (providerChoice) {
  const providers = [...document.querySelectorAll('[data-llm-provider]')].map(panel => {
    const provider = panel.dataset.llmProvider
    const base = panel.hasAttribute('data-legacy-llm')
      ? '/api/v1/settings/openrouter'
      : '/settings/shared/ai/' + provider
    const selects = [...panel.querySelectorAll('[data-model]')]
    const refresh = panel.querySelector('[data-load-models]')
    const test = panel.querySelector('[data-test-llm]')
    const free = panel.querySelector('[data-free-models]')
    const status = panel.querySelector('[data-catalog-status]')
    const testStatus = panel.querySelector('[data-test-status]')
    let models = []

    function paint() {
      for (const select of selects) {
        const selected = select.selectedOptions[0]
        const current = select.value
        const options = models.filter(model => (
          (!select.hasAttribute('data-model-vision') || model.vision) &&
          (!free?.checked || model.free)
        ))
        select.replaceChildren(select.options[0])
        if (current && !options.some(model => model.id === current)) select.add(selected)
        for (const model of options) {
          const label = model.name === model.id ? model.id : model.name + ' (' + model.id + ')'
          select.add(new Option(label, model.id))
        }
        select.value = current
      }
    }

    async function load(refreshCatalog = false) {
      if (refresh.disabled || (models.length && !refreshCatalog)) return
      refresh.disabled = true
      status.textContent = 'Modellliste wird geladen …'
      try {
        const response = await fetch(base + '/models?refresh=' + refreshCatalog)
        if (!response.ok) throw new Error()
        const catalog = await response.json()
        if (catalog.error) throw new Error(catalog.error)
        models = catalog.models
        paint()
        status.textContent = models.length ? '' : 'Keine Modelle verfügbar.'
      } catch (error) {
        status.textContent = error.message || 'Modellliste konnte nicht geladen werden.'
      } finally {
        refresh.disabled = false
      }
    }

    refresh.addEventListener('click', () => load(true))
    free?.addEventListener('change', paint)
    test.addEventListener('click', async () => {
      const model = panel.querySelector('[name="' + provider + '_model_text"]').value || selects[0].value
      if (!model) {
        testStatus.textContent = 'Bitte ein Text- oder Chat-Modell auswählen.'
        return
      }
      test.disabled = true
      testStatus.textContent = 'Verbindung wird geprüft …'
      try {
        const response = await fetch(base + '/test', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ model }),
        })
        if (!response.ok) throw new Error()
        testStatus.textContent = (await response.json()).message
      } catch {
        testStatus.textContent = 'Verbindungstest fehlgeschlagen.'
      } finally {
        test.disabled = false
      }
    })
    return { provider, panel, load }
  })

  function showProvider() {
    for (const entry of providers) {
      entry.panel.hidden = entry.provider !== providerChoice.value
      if (!entry.panel.hidden) entry.load()
    }
  }

  providerChoice.addEventListener('change', showProvider)
  showProvider()
}

const root = document.getElementById('ai-overview')
if (root) {
  try { root.appendChild(await commonOverview()) }
  catch { root.textContent = 'Kostenübersicht derzeit nicht verfügbar.' }
}

const system = document.getElementById('system-overview')
if(system) {
  try { system.appendChild(await systemOverview()) }
  catch(error) { system.textContent = 'Systeminformationen konnten nicht geladen werden: ' + error.message }
}
