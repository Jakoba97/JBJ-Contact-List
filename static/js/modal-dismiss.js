// Click outside a pop-up box (on the dimmed background) to close it, the
// same as pressing its × button. Works for every `.modal` on the page,
// including ones opened later.
//
// The press has to start on the background too: if you start selecting text
// inside the box and let go outside it, the box stays open.
(function(){
  let downOnBackdrop = null

  document.addEventListener('mousedown', (e) => {
    downOnBackdrop = e.target.classList && e.target.classList.contains('modal') ? e.target : null
  })

  document.addEventListener('click', (e) => {
    const modal = e.target
    if(!modal.classList || !modal.classList.contains('modal') || modal !== downOnBackdrop) return
    downOnBackdrop = null
    const closeBtn = modal.querySelector('.close')
    if(closeBtn) closeBtn.click()          // runs the box's own close code
    else modal.style.display = 'none'
  })
})()
