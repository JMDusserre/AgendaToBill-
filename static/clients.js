function editClient(btn) {
    document.getElementById('form-eleve').value = btn.getAttribute('data-nom');
    document.getElementById('form-original').value = btn.getAttribute('data-nom');
    document.getElementById('form-tarif').value = btn.getAttribute('data-tarif');
    document.getElementById('form-parent').value = btn.getAttribute('data-parent');
    document.getElementById('form-adresse').value = btn.getAttribute('data-adresse');
    window.scrollTo({ top: 0, behavior: 'smooth' });
}
function resetClientForm() {
    ['form-eleve', 'form-original', 'form-tarif', 'form-parent', 'form-adresse'].forEach(function(id) {
        var field = document.getElementById(id);
        if (field) field.value = '';
    });
}
