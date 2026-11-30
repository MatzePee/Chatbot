(() => {
  const panel = document.getElementById('video-tools')
  const button = panel?.querySelector('button')
  if (!button) return
  const status = panel.querySelector('[role=status]')
  button.addEventListener('click', async () => {
    button.disabled = true
    status.textContent = 'FFmpeg und FFprobe werden heruntergeladen und geprüft …'
    window.CreatorStudioLive?.begin()
    try {
      const response = await fetch('/settings/shared/video-tools', {method: 'POST'})
      const result = await response.json()
      if (!response.ok || !result.ready) throw new Error(result.detail || 'Installation fehlgeschlagen.')
      status.textContent = 'FFmpeg und FFprobe sind einsatzbereit. Du kannst die MP4-Datei erneut hochladen.'
      button.hidden = true
    } catch (error) {
      status.textContent = error.message
      button.disabled = false
    } finally {
      window.CreatorStudioLive?.end()
    }
  })
})()
