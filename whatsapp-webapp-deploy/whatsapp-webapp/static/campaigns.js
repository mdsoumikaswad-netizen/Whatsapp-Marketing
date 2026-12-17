const form = document.getElementById('campaign-form');
const template = document.getElementById('template');
const mode = document.getElementById('mode');
const liveOption = mode.options[1];
const preview = document.getElementById('template-preview');
const confirmation = document.getElementById('confirmation');
const checkbox = confirmation.querySelector('input');
const button = document.getElementById('campaign-submit');
let catalog = {};
let notice = '';

function updateCampaignForm() {
    const selected = catalog[template.value];
    liveOption.disabled = !selected;
    if (!selected) mode.value = 'yes';
    const live = mode.value === 'no';
    confirmation.hidden = !live;
    checkbox.required = live;
    checkbox.checked = false;
    button.textContent = live ? 'Queue live campaign' : 'Run test';
    preview.textContent = selected
        ? selected.body.replaceAll('{{1}}', '[Customer name]')
        : notice;
}

template.addEventListener('change', updateCampaignForm);
mode.addEventListener('change', updateCampaignForm);
form.addEventListener('submit', () => { button.disabled = true; });
window.addEventListener('pageshow', () => { button.disabled = false; });

async function loadTemplates() {
    if (form.dataset.connected !== 'yes') return;
    preview.textContent = 'Loading approved templates…';
    try {
        const response = await fetch('/templates');
        if (!response.ok) throw new Error('Template catalog unavailable');
        catalog = await response.json();
        for (const [key, item] of Object.entries(catalog)) {
            template.add(new Option(item.name + ' (' + item.language + ')', key));
        }
        if (!Object.keys(catalog).length) {
            notice = 'No approved text marketing templates are available.';
        }
    } catch {
        notice = 'Could not load approved templates. Refresh to try again.';
    }
    updateCampaignForm();
}

loadTemplates();
