#include "grow_light.h"
#include "pwm_output.h"

static pwm_output_t output = {.gpio = 15, .timer = LEDC_TIMER_3, .channel = LEDC_CHANNEL_3};

esp_err_t grow_light_init(void)
{
    return pwm_output_init(&output);
}

esp_err_t grow_light_set_duty_percent(uint8_t percent)
{
    return pwm_output_set(&output, percent);
}

esp_err_t grow_light_stop(void)
{
    return pwm_output_set(&output, 0);
}
