#include "pwm_output.h"
#include "esp_check.h"

static const char *TAG = "pwm_output";

esp_err_t pwm_output_init(pwm_output_t *output)
{
    if (output->initialized) return ESP_OK;
    const ledc_timer_config_t timer = {
        .speed_mode = LEDC_LOW_SPEED_MODE, .duty_resolution = LEDC_TIMER_10_BIT,
        .timer_num = output->timer, .freq_hz = 20000, .clk_cfg = LEDC_AUTO_CLK,
    };
    ESP_RETURN_ON_ERROR(ledc_timer_config(&timer), TAG, "timer init failed");
    const ledc_channel_config_t channel = {
        .gpio_num = output->gpio, .channel = output->channel, .timer_sel = output->timer,
        .speed_mode = LEDC_LOW_SPEED_MODE, .intr_type = LEDC_INTR_DISABLE,
        .sleep_mode = LEDC_SLEEP_MODE_NO_ALIVE_NO_PD, .duty = 0, .hpoint = 0,
    };
    ESP_RETURN_ON_ERROR(ledc_channel_config(&channel), TAG, "channel init failed");
    output->initialized = true;
    return ESP_OK;
}

esp_err_t pwm_output_set(const pwm_output_t *output, uint8_t percent)
{
    if (!output->initialized) return ESP_ERR_INVALID_STATE;
    if (percent > 100) return ESP_ERR_INVALID_ARG;
    const uint32_t period = 1U << LEDC_TIMER_10_BIT;
    const uint32_t duty = percent == 100 ? period - 1 : period * percent / 100;
    ESP_RETURN_ON_ERROR(ledc_set_duty(LEDC_LOW_SPEED_MODE, output->channel, duty), TAG, "set duty failed");
    return ledc_update_duty(LEDC_LOW_SPEED_MODE, output->channel);
}
