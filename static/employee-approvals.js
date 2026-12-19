document.querySelectorAll('[data-employee-approvals]').forEach(panel => {
  panel.addEventListener('click', async event => {
    const button = event.target.closest('button[data-decision]');
    if (!button || button.disabled) return;
    const { request, decision, order, shopify, tracking, status } = button.dataset;
    if (request && decision === 'approve' && !window.confirm('Approve this request and apply it now?')) return;

    const actions = [...button.closest('.approval-actions').querySelectorAll('button')];
    actions.forEach(action => { action.disabled = true; });
    const feedback = panel.querySelector('.approval-feedback');
    feedback.textContent = 'Updating request…';
    try {
      const response = await fetch('/employee_status/approve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(request
          ? { request_id: request, decision }
          : { order_id: order, shopify_id: shopify, tracking_number: tracking, requested_status: status }),
      });
      const result = await response.json();
      if (!response.ok || !result.success) throw new Error(result.error || 'Could not resolve the request.');
      feedback.textContent = result.message || 'Approval applied.';
      window.setTimeout(() => location.reload(), 800);
    } catch (error) {
      feedback.textContent = error.message || 'Could not resolve the request.';
      actions.forEach(action => { action.disabled = false; });
    }
  });
});
