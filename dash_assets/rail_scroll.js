// Arrows while the setup rail has more options below or above its visible part; a click scrolls there
(function () {
    let pending = false;
    function update() {
        pending = false;
        const rail = document.querySelector('.ao-rail');
        if (!rail) return;
        const scrolls = getComputedStyle(rail).overflowY === 'auto';
        rail.classList.toggle('ao-more-below', scrolls && rail.scrollHeight - rail.scrollTop - rail.clientHeight > 8);
        rail.classList.toggle('ao-more-above', scrolls && rail.scrollTop > 8);
    }
    function schedule() {
        if (!pending) { pending = true; requestAnimationFrame(update); }
    }
    document.addEventListener('scroll', schedule, true);  // Scroll does not bubble: capture
    window.addEventListener('resize', schedule);
    new MutationObserver(schedule).observe(document.documentElement, {childList: true, subtree: true, attributes: true, attributeFilter: ['hidden', 'class']});
    document.addEventListener('click', function (event) {
        const arrow = event.target.closest('#rail-down, #rail-up');
        if (arrow) {
            const rail = document.querySelector('.ao-rail');
            rail.scrollBy({top: rail.clientHeight * (arrow.id === 'rail-up' ? -0.7 : 0.7), behavior: 'smooth'});
        }
    });
})();
