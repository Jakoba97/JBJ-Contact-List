// "Copy to Group / Organization" dialog, shared by the contacts table and
// the group page.
//
//   openCopyContactsDialog({
//     title, subtitle,
//     contacts: [{id, name, detail}],   // shows a checklist (Select all + one by one)
//     ids: [1, 2, 3],                   // or: already-chosen ids, shown as a count
//     target: 'group' | 'organization', // which tab starts selected
//     excludeGroupId,                   // hide this group from the group list
//     onDone(result),                   // called after a successful copy
//   })
//
// Adding to a group just adds membership. Adding to an organization sets the
// contact's Company to it -- or, for a council-district org, their District.
// All names are put in with textContent / new Option, never as HTML.
(function(){
  const NEW = '__new__'
  let styled = false

  function addStyles(){
    if(styled) return
    styled = true
    const css = `
      .cc-overlay{position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:1100;display:flex;align-items:center;justify-content:center;padding:16px}
      .cc-modal{background:#fff;border-radius:16px;padding:24px;width:540px;max-width:100%;max-height:88vh;display:flex;flex-direction:column;gap:12px;box-shadow:0 20px 60px rgba(0,0,0,.3);font-size:14px;color:#222}
      .cc-modal h3{margin:0;font-size:18px}
      .cc-sub{margin:-6px 0 0;color:#666;font-size:13px}
      .cc-tabs{display:flex;gap:6px}
      .cc-tab{flex:1;padding:9px;border:1px solid #ddd;border-radius:10px;background:#f7f7f7;cursor:pointer;font-weight:600;font-size:13px}
      .cc-tab.active{background:var(--maroon,#AD0304);border-color:var(--maroon,#AD0304);color:#fff}
      .cc-label{display:flex;flex-direction:column;gap:5px;font-size:12px;font-weight:700;color:#444}
      .cc-modal select,.cc-modal input[type=text]{padding:8px 10px;border:1px solid #ccc;border-radius:8px;font-size:13px;font-family:inherit}
      .cc-note{margin:0;font-size:12px;color:#666}
      .cc-list-head{display:flex;justify-content:space-between;align-items:center;font-size:12px;font-weight:700;color:#444}
      .cc-list-head label{font-weight:600;color:#666;display:flex;gap:6px;align-items:center;cursor:pointer}
      .cc-list{border:1px solid #e5e7eb;border-radius:10px;overflow-y:auto;max-height:260px}
      .cc-item{display:flex;gap:10px;align-items:flex-start;padding:8px 12px;border-bottom:1px solid #f1f1f1;cursor:pointer;font-size:13px}
      .cc-item:last-child{border-bottom:0}
      .cc-item small{display:block;color:#888;font-size:12px}
      .cc-count{margin:0;font-weight:600}
      .cc-msg{margin:0;font-size:13px;font-weight:600}
      .cc-msg.error{color:#b91c1c}.cc-msg.ok{color:#166534}
      .cc-actions{display:flex;gap:10px;justify-content:flex-end}
      .cc-actions button{padding:9px 18px;border-radius:8px;font-size:14px;cursor:pointer}
      .cc-cancel{border:1px solid #ddd;background:#f5f5f5}
      .cc-submit{border:0;background:var(--maroon,#AD0304);color:#fff;font-weight:600}
      .cc-submit:disabled{opacity:.6;cursor:default}
    `
    const style = document.createElement('style')
    style.textContent = css
    document.head.appendChild(style)
  }

  function make(tag, props, children){
    const n = document.createElement(tag)
    Object.assign(n, props || {})
    ;(children || []).forEach(c => n.append(c))
    return n
  }

  async function postJSON(url, body){
    const res = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)})
    let data = {}
    try{ data = await res.json() }catch(e){}
    return {res, data}
  }

  window.openCopyContactsDialog = async function(opts){
    addStyles()
    let target = opts.target === 'organization' ? 'organization' : 'group'

    const overlay = make('div', {className:'cc-overlay'})
    overlay.setAttribute('role', 'dialog')
    overlay.setAttribute('aria-modal', 'true')
    const modal = make('div', {className:'cc-modal'})
    overlay.append(modal)
    modal.append(make('h3', {textContent: opts.title || 'Copy to Campaign or Organization'}))
    if(opts.subtitle) modal.append(make('p', {className:'cc-sub', textContent: opts.subtitle}))

    const tabGroup = make('button', {type:'button', className:'cc-tab', textContent:'Campaign'})
    const tabOrg = make('button', {type:'button', className:'cc-tab', textContent:'Organization'})
    modal.append(make('div', {className:'cc-tabs'}, [tabGroup, tabOrg]))

    // Group picker
    const groupSelect = make('select')
    const groupNew = make('input', {type:'text', placeholder:'New campaign name', hidden:true})
    const groupPane = make('div', {}, [make('label', {className:'cc-label'}, ['Campaign', groupSelect, groupNew])])

    // Organization picker
    const orgSelect = make('select')
    const orgNew = make('input', {type:'text', placeholder:'New organization name'})
    const orgCategory = make('select')
    const orgNewWrap = make('div', {hidden:true, style:'display:flex;flex-direction:column;gap:8px'}, [
      orgNew, make('label', {className:'cc-label'}, ['Select category', orgCategory]),
    ])
    const orgNote = make('p', {className:'cc-note'})
    const orgPane = make('div', {style:'display:flex;flex-direction:column;gap:8px'}, [
      make('label', {className:'cc-label'}, ['Organization', orgSelect]), orgNewWrap, orgNote,
    ])
    modal.append(groupPane, orgPane)

    // Who gets copied
    let boxes = []
    const countLine = make('p', {className:'cc-count'})
    if(opts.contacts){
      const all = make('input', {type:'checkbox', checked:true})
      const head = make('div', {className:'cc-list-head'}, [
        make('span', {textContent:'Contacts'}),
        make('label', {}, [all, 'Select all']),
      ])
      const list = make('div', {className:'cc-list'})
      opts.contacts.forEach(c => {
        const cb = make('input', {type:'checkbox', checked:true, value:String(c.id)})
        const text = make('span', {textContent: c.name || '(no name)'})
        if(c.detail) text.append(make('small', {textContent: c.detail}))
        list.append(make('label', {className:'cc-item'}, [cb, text]))
        boxes.push(cb)
      })
      const sync = ()=>{
        const n = boxes.filter(b => b.checked).length
        all.checked = n === boxes.length
        all.indeterminate = n > 0 && n < boxes.length
        countLine.textContent = `${n} of ${boxes.length} selected`
      }
      all.addEventListener('change', ()=>{ boxes.forEach(b => { b.checked = all.checked }); sync() })
      boxes.forEach(b => b.addEventListener('change', sync))
      modal.append(head, list, countLine)
      sync()
    } else {
      const n = (opts.ids || []).length
      countLine.textContent = `${n} contact${n===1?'':'s'} selected`
      modal.append(countLine)
    }
    const chosenIds = ()=> opts.contacts ? boxes.filter(b => b.checked).map(b => parseInt(b.value, 10)) : (opts.ids || []).slice()

    const msg = make('p', {className:'cc-msg', hidden:true})
    const cancel = make('button', {type:'button', className:'cc-cancel', textContent:'Close'})
    const submit = make('button', {type:'button', className:'cc-submit', textContent:'Copy'})
    modal.append(msg, make('div', {className:'cc-actions'}, [cancel, submit]))

    const show = (text, kind)=>{ msg.textContent = text; msg.className = 'cc-msg ' + kind; msg.hidden = false }
    const close = ()=>{ overlay.remove(); document.removeEventListener('keydown', onKey) }
    const onKey = (e)=>{ if(e.key === 'Escape') close() }
    document.addEventListener('keydown', onKey)
    cancel.addEventListener('click', close)
    let downOnBackdrop = false
    overlay.addEventListener('mousedown', e => { downOnBackdrop = e.target === overlay })
    overlay.addEventListener('click', e => { if(e.target === overlay && downOnBackdrop) close() })

    function setTarget(t){
      target = t
      tabGroup.classList.toggle('active', t === 'group')
      tabOrg.classList.toggle('active', t === 'organization')
      groupPane.hidden = t !== 'group'
      orgPane.hidden = t !== 'organization'
      orgPane.style.display = t === 'organization' ? 'flex' : 'none'
      submit.textContent = t === 'group' ? 'Add to Campaign' : 'Add to Organization'
      msg.hidden = true
    }
    tabGroup.addEventListener('click', ()=> setTarget('group'))
    tabOrg.addEventListener('click', ()=> setTarget('organization'))

    groupSelect.addEventListener('change', ()=>{
      groupNew.hidden = groupSelect.value !== NEW
      if(!groupNew.hidden) groupNew.focus()
    })
    const updateOrgNote = ()=>{
      const opt = orgSelect.selectedOptions[0]
      const isDistrict = opt && districts.has(opt.value.toLowerCase())
      orgNote.textContent = orgSelect.value === NEW || !orgSelect.value ? ''
        : isDistrict ? "Adds this district to each contact (alongside any others). Their company stays the same."
        : "Sets each contact's Company to this organization."
    }
    orgSelect.addEventListener('change', ()=>{
      orgNewWrap.hidden = orgSelect.value !== NEW
      orgNewWrap.style.display = orgNewWrap.hidden ? 'none' : 'flex'
      if(!orgNewWrap.hidden) orgNew.focus()
      updateOrgNote()
    })

    let districts = new Set()
    setTarget(target)
    orgNewWrap.style.display = 'none'
    document.body.appendChild(overlay)

    // Fill the pickers
    submit.disabled = true
    try{
      const res = await fetch('/api/copy-targets')
      const t = await res.json()
      districts = new Set((t.districts || []).map(d => d.toLowerCase()))
      groupSelect.append(new Option('Choose a campaign…', ''))
      ;(t.groups || []).filter(g => g.id !== opts.excludeGroupId).forEach(g => {
        groupSelect.append(new Option(`${g.name} (${g.contact_count})`, String(g.id)))
      })
      groupSelect.append(new Option('+ Create new campaign…', NEW))

      orgSelect.append(new Option('Choose an organization…', ''))
      const byCat = {}
      ;(t.organizations || []).forEach(o => { (byCat[o.category] = byCat[o.category] || []).push(o) })
      const cats = (t.org_categories || []).slice()
      Object.keys(byCat).forEach(c => { if(!cats.includes(c)) cats.push(c) })
      cats.forEach(cat => {
        if(!byCat[cat]) return
        const og = document.createElement('optgroup')
        og.label = cat
        byCat[cat].forEach(o => {
          const opt = new Option(o.name, o.name)
          opt.dataset.category = cat
          og.append(opt)
        })
        orgSelect.append(og)
      })
      orgSelect.append(new Option('+ Create new organization…', NEW))
      orgCategory.append(new Option('Choose a category…', ''))
      ;(t.org_categories || []).forEach(c => orgCategory.append(new Option(c, c)))
      submit.disabled = false
    }catch(e){
      show('Could not load campaigns and organizations.', 'error')
    }

    submit.addEventListener('click', async ()=>{
      const ids = chosenIds()
      if(!ids.length){ show('Select at least one contact.', 'error'); return }
      submit.disabled = true
      try{
        let result
        if(target === 'group'){
          let groupId = groupSelect.value
          let groupName = groupSelect.selectedOptions[0] ? groupSelect.selectedOptions[0].textContent : ''
          if(!groupId){ show('Choose a campaign.', 'error'); return }
          if(groupId === NEW){
            groupName = groupNew.value.trim()
            if(!groupName){ show('Type a name for the new campaign.', 'error'); return }
            const {res, data} = await postJSON('/api/groups', {name: groupName})
            if(res.status === 409 && data.id) groupId = data.id
            else if(!res.ok){ show(data.error || 'Could not create the campaign.', 'error'); return }
            else groupId = data.id
          }
          const {res, data} = await postJSON(`/api/groups/${groupId}/contacts`, {contact_ids: ids})
          if(!res.ok){ show(data.error || 'Could not add contacts to the campaign.', 'error'); return }
          result = {target:'group', id: groupId, name: data.name || groupName, count: ids.length}
          show(`Added ${ids.length} contact${ids.length===1?'':'s'} to ${result.name}.`, 'ok')
        } else {
          let name = orgSelect.value, category = ''
          if(!name){ show('Choose an organization.', 'error'); return }
          if(name === NEW){
            name = orgNew.value.trim()
            category = orgCategory.value
            if(!name){ show('Type a name for the new organization.', 'error'); return }
            if(!category){ show('Select a category for the new organization.', 'error'); return }
          }
          const {res, data} = await postJSON('/api/organizations/add-contacts', {organization: name, category, contact_ids: ids})
          if(!res.ok){ show(data.error || 'Could not add contacts to the organization.', 'error'); return }
          result = {target:'organization', name: data.organization, count: data.contacts, created: data.organization_created}
          show(`Added ${data.contacts} contact${data.contacts===1?'':'s'} to ${data.organization}.`, 'ok')
        }
        if(opts.onDone) opts.onDone(result)
      }catch(e){
        show('Something went wrong. Please try again.', 'error')
      }finally{
        submit.disabled = false
      }
    })
  }
})()
